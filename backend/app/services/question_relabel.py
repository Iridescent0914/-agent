"""Relabel the shared question bank against one frozen exam-point tree."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import ExamPoint, KnowledgePoint, Question, QuestionRelabelJob
from app.services.assets import question_asset_png
from app.services.knowledge_catalog import formal_question_literacy
from app.services.question_import import ImportProblem
from app.services.question_import_s2 import FLASH_MODEL
from app.services.question_import_s3_labels import (
    GROUP_SIZE, MAX_GROUP_CHARACTERS, MAX_IMAGES_PER_GROUP,
    QwenLabelProvider, _allowed_exam_points, _text_cost, validate_suggestions,
)


logger = logging.getLogger(__name__)
MIN_CALL_RESERVE_CNY = 0.10


def _fingerprint(question: Question) -> str:
    value = {"question_text": question.question_text, "options": question.options,
             "assets": question.assets}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def configured() -> bool:
    settings = get_settings()
    return bool(settings.question_import_s2_enabled and settings.question_import_s2_api_key
                and settings.question_import_s2_base_url.startswith("https://")
                and settings.question_import_s2_model == FLASH_MODEL)


def serialize(job: QuestionRelabelJob) -> dict:
    return {"id": job.id, "status": job.status, "model": job.model,
            "can_resume": (job.status in {"failed", "paused"} and configured()
                           and job.model == get_settings().question_import_s2_model
                           and job.calls < get_settings().question_relabel_max_calls
                           and job.estimated_cny + MIN_CALL_RESERVE_CNY <= job.budget_cny),
            "total_count": job.total_count, "processed_count": job.processed_count,
            "updated_count": job.updated_count, "unchanged_count": job.unchanged_count,
            "uncertain_count": job.uncertain_count, "skipped_count": job.skipped_count,
            "calls": job.calls, "budget_cny": job.budget_cny,
            "estimated_cny": job.estimated_cny, "error_message": job.error_message,
            "requested_by": job.requested_by, "created_at": job.created_at,
            "completed_at": job.completed_at}


def _snapshot(question: Question) -> dict:
    return {"item_id": str(question.id), "revision": question.review_revision,
            "fingerprint": _fingerprint(question), "question_text": question.question_text,
            "options": question.options or [],
            "asset_ids": [asset["path"] for asset in (question.assets or [])
                          if isinstance(asset, dict) and isinstance(asset.get("path"), str)]}


def start(db: Session, actor: str) -> QuestionRelabelJob:
    if not configured():
        raise HTTPException(409, "题库标签模型尚未配置，请先配置批量导入所用的 Flash 模型")
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530054)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530053)"))
    active = db.scalar(select(QuestionRelabelJob.id).where(
        QuestionRelabelJob.status.in_(["queued", "processing"])).limit(1))
    if active is not None:
        raise HTTPException(409, "已有全题库重新打标签任务在运行")
    allowed = _allowed_exam_points(db)
    if not allowed:
        raise HTTPException(409, "当前知识点—考点树中没有可用的正式考点")
    allowed = {point_id: {**point,
                          "core_literacy": formal_question_literacy(point["main_kp_code"])}
               for point_id, point in allowed.items()}
    questions = [_snapshot(question) for question in db.scalars(select(Question).where(
        Question.archived_at.is_(None)).order_by(Question.id))]
    if not questions:
        raise HTTPException(409, "题库中没有可重新打标签的题目")
    job = QuestionRelabelJob(
        requested_by=actor, status="queued", model=get_settings().question_import_s2_model,
        catalog=allowed, questions=questions, total_count=len(questions),
        budget_cny=get_settings().question_relabel_max_budget_cny,
    )
    db.add(job)
    db.flush()
    return job


def latest(db: Session) -> QuestionRelabelJob | None:
    return db.scalar(select(QuestionRelabelJob).order_by(
        QuestionRelabelJob.created_at.desc(), QuestionRelabelJob.id.desc()).limit(1))


def resume(db: Session, job_id: uuid.UUID) -> QuestionRelabelJob:
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    job = db.scalar(select(QuestionRelabelJob).where(
        QuestionRelabelJob.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(404, "任务不存在")
    if job.status not in {"failed", "paused"}:
        raise HTTPException(409, "只能继续失败或暂停的任务")
    if not configured() or job.model != get_settings().question_import_s2_model:
        raise HTTPException(409, "原任务所用模型已不可用，请检查配置")
    if job.estimated_cny + MIN_CALL_RESERVE_CNY > job.budget_cny or job.calls >= get_settings().question_relabel_max_calls:
        raise HTTPException(409, "任务预算或调用次数已用完，请联系管理员调整配置")
    if db.scalar(select(QuestionRelabelJob.id).where(
            QuestionRelabelJob.status.in_(["queued", "processing"])).limit(1)) is not None:
        raise HTTPException(409, "已有全题库重新打标签任务在运行")
    job.status = "queued"
    job.error_message = None
    job.lease_until = None
    return job


def _next_group(items: list[dict], cursor: int) -> tuple[list[dict], int]:
    group: list[dict] = []
    size = image_count = 0
    for entry in items[cursor:]:
        length = len(json.dumps(entry, ensure_ascii=False))
        count = len(entry["asset_ids"])
        if length > MAX_GROUP_CHARACTERS or count > MAX_IMAGES_PER_GROUP:
            if group:
                break
            raise ValueError("有单题内容或图片超出模型标签任务上限，请先整理该题")
        if group and (len(group) >= GROUP_SIZE or size + length > MAX_GROUP_CHARACTERS
                      or image_count + count > MAX_IMAGES_PER_GROUP):
            break
        group.append(entry)
        size += length
        image_count += count
    return group, cursor + len(group)


def _images(group: list[dict]) -> tuple[dict[str, list[tuple[str, bytes]]], set[str]]:
    images: dict[str, list[tuple[str, bytes]]] = {}
    missing: set[str] = set()
    for entry in group:
        files = []
        for path in entry["asset_ids"]:
            png = question_asset_png(path)
            if png is None:
                missing.add(entry["item_id"])
            else:
                files.append((path, png))
        images[entry["item_id"]] = files
    return images, missing


def _apply(db: Session, job: QuestionRelabelJob, group: list[dict], suggestions: list[dict],
           missing_images: set[str]) -> None:
    # Exam-point edits use this lock, so the frozen IDs are checked against a
    # stable live tree before any question is updated.
    db.execute(text("SELECT pg_advisory_xact_lock(530054)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530053)"))
    points = {str(point.id): point for point in db.scalars(select(ExamPoint))}
    knowledge = {point.code: point for point in db.scalars(select(KnowledgePoint))}
    by_id = {entry["item_id"]: entry for entry in group}
    now = datetime.now(timezone.utc)
    for suggestion in suggestions:
        item_id = suggestion["item_id"]
        entry = by_id[item_id]
        if item_id in missing_images or not suggestion["main_exam_point_id"]:
            job.uncertain_count += 1
            continue
        point_id = suggestion["main_exam_point_id"]
        frozen = job.catalog[point_id]
        point = points.get(point_id)
        code = frozen["main_kp_code"]
        question = db.scalar(select(Question).where(Question.id == uuid.UUID(item_id)).with_for_update())
        if (question is None or question.archived_at is not None
                or question.review_revision != entry["revision"]
                or _fingerprint(question) != entry["fingerprint"]
                or point is None or point.knowledge_point_key != code
                or point.name != frozen["exam_point_name"]
                or point.is_default != frozen["is_default"]):
            job.skipped_count += 1
            continue
        kp = knowledge.get(code)
        if kp is None:
            kp = KnowledgePoint(code=code, name=frozen["name"],
                                chapter_code=frozen["chapter_code"],
                                chapter_name=frozen["chapter_name"],
                                section=frozen["section"], sort_order=0,
                                core_competencies=frozen["core_competencies"])
            db.add(kp)
            db.flush()
            knowledge[code] = kp
        elif (kp.name != frozen["name"] or kp.chapter_code != frozen["chapter_code"]
              or kp.chapter_name != frozen["chapter_name"]):
            job.skipped_count += 1
            continue
        new_exam_id = None if point.is_default else point.id
        new_literacy = frozen["core_literacy"]
        if (question.main_knowledge_point_id == kp.id and question.exam_point_id == new_exam_id
                and question.grade == frozen["grade"]
                and question.chapter_code == frozen["chapter_code"]
                and question.chapter_name == frozen["chapter_name"]
                and question.section == frozen["section"]
                and question.core_literacy == new_literacy):
            job.unchanged_count += 1
            continue
        old = {"knowledge_point_id": str(question.main_knowledge_point_id),
               "exam_point_id": str(question.exam_point_id) if question.exam_point_id else None}
        before = question.review_revision
        question.main_knowledge_point_id = kp.id
        question.exam_point_id = new_exam_id
        question.grade = frozen["grade"]
        question.chapter_code = frozen["chapter_code"]
        question.chapter_name = frozen["chapter_name"]
        question.section = frozen["section"]
        question.core_literacy = new_literacy
        question.review_revision += 1
        question.review_history = [*(question.review_history or []), {
            "event_id": str(uuid.uuid4()), "type": "ai_relabel", "at": now.isoformat(),
            "operator": job.requested_by, "model": job.model, "job_id": str(job.id),
            "before": old, "after": {"knowledge_point_id": str(kp.id),
                                       "exam_point_id": str(new_exam_id) if new_exam_id else None},
            "before_revision": before, "after_revision": question.review_revision,
        }]
        job.updated_count += 1
    job.processed_count += len(group)


def process_one() -> bool:
    """Process one bounded model group; never hold a database lock over the call."""
    with SessionLocal() as db:
        stale = db.scalar(select(QuestionRelabelJob).where(
            QuestionRelabelJob.status == "processing",
            QuestionRelabelJob.lease_until < datetime.now(timezone.utc),
        ).with_for_update(skip_locked=True).limit(1))
        if stale is not None:
            stale.status = "failed"
            stale.error_message = "任务中断，请点击继续；当前分组可能产生一次重复模型费用"
            stale.lease_until = None
            db.commit()
            return True
        job = db.scalar(select(QuestionRelabelJob).where(
            QuestionRelabelJob.status == "queued").order_by(
                QuestionRelabelJob.created_at).with_for_update(skip_locked=True).limit(1))
        if job is None:
            return False
        if not configured() or job.model != get_settings().question_import_s2_model:
            job.status = "failed"
            job.error_message = "任务所用模型已不可用，请检查配置"
            db.commit()
            return True
        if job.cursor >= job.total_count:
            job.status = "completed"
            job.completed_at = datetime.now(timezone.utc)
            db.commit()
            return True
        if (job.calls >= get_settings().question_relabel_max_calls
                or job.estimated_cny + MIN_CALL_RESERVE_CNY > job.budget_cny):
            job.status = "paused"
            job.error_message = "模型调用次数或费用预算已达到上限"
            db.commit()
            return True
        try:
            group, end = _next_group(job.questions, job.cursor)
        except ValueError:
            # A malformed oversized question must not prevent the remaining
            # bank from being processed.
            job.skipped_count += 1
            job.processed_count += 1
            job.cursor += 1
            if job.cursor == job.total_count:
                job.status = "completed"
                job.completed_at = datetime.now(timezone.utc)
            db.commit()
            return True
        job_id = job.id
        allowed = job.catalog
        job.status = "processing"
        job.lease_until = datetime.now(timezone.utc) + timedelta(
            seconds=get_settings().question_import_s2_timeout_seconds + 120)
        db.commit()

    provider = QwenLabelProvider()
    try:
        images, missing = _images(group)
        suggestions, meta = provider.suggest(group, allowed, images)
        suggestions = validate_suggestions({"suggestions": suggestions}, group, allowed)
        cost = meta.get("estimated_cny")
        if cost is None:
            raise ValueError("模型未返回可核算的费用，任务已停止")
    except (ImportProblem, ValueError) as exc:
        error = str(exc)
        suggestions = []
        cost = None
        missing = set()
    except Exception:
        logger.exception("question relabel group failed for job %s", job_id)
        error = "标签任务处理失败，请检查服务端日志"
        suggestions = []
        cost = None
        missing = set()
    else:
        error = None

    raw = provider.last_response
    usage = raw.get("usage") if isinstance(raw, dict) else None
    failed_call_cost = _text_cost(usage or {}) if error and usage else None

    with SessionLocal() as db:
        job = db.scalar(select(QuestionRelabelJob).where(
            QuestionRelabelJob.id == job_id).with_for_update())
        if job is None or job.status != "processing" or job.cursor != end - len(group):
            return True
        if error:
            job.status = "failed"
            job.error_message = error
            if raw is not None:
                job.calls += 1
                if failed_call_cost is not None:
                    job.estimated_cny = round(job.estimated_cny + failed_call_cost, 6)
        else:
            try:
                _apply(db, job, group, suggestions, missing)
                job.cursor = end
                job.calls += 1
                job.estimated_cny = round(job.estimated_cny + cost, 6)
                job.status = "completed" if end == job.total_count else "queued"
                if job.status == "completed":
                    job.completed_at = datetime.now(timezone.utc)
                job.error_message = None
            except Exception:
                db.rollback()
                logger.exception("question relabel apply failed for job %s", job_id)
                with SessionLocal() as failure_db:
                    failed = failure_db.get(QuestionRelabelJob, job_id)
                    if failed is not None:
                        failed.status = "failed"
                        failed.error_message = "标签结果写入失败，请检查服务端日志"
                        failed.lease_until = None
                        failure_db.commit()
                return True
        job.lease_until = None
        db.commit()
    return True
