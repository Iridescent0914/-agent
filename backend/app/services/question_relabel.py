"""Relabel the shared question bank against one frozen exam-point tree."""

from __future__ import annotations

import hashlib
import json
import logging
import multiprocessing
import time
import uuid
from concurrent.futures import Future, wait
from datetime import datetime, timedelta, timezone
from threading import BoundedSemaphore, Event, Thread

from fastapi import HTTPException
from sqlalchemy import String, and_, cast, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, aliased, defer

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import (ExamPoint, KnowledgePoint, Question, QuestionRelabelAttempt,
                        QuestionRelabelJob, QuestionRelabelResult, QuestionRelabelReviewDraft)
from app.services.assets import question_asset_png, resolve_assets
from app.services.knowledge_catalog import formal_question_literacy
from app.services.question_import import ImportProblem
from app.services.question_import_s2 import FLASH_MODEL
from app.services.question_import_s3_labels import (
    GROUP_SIZE, MAX_GROUP_CHARACTERS, MAX_IMAGES_PER_GROUP,
    _allowed_exam_points, _text_cost,
)
from app.services.question_relabel_provider import QwenExamPointProvider, validate_exam_suggestions


logger = logging.getLogger(__name__)
MIN_CALL_RESERVE_CNY = 0.10
MAX_TEACHER_BUDGET_CNY = 1000.0
RELABEL_HEARTBEAT_SECONDS = 30.0
RELABEL_MAX_MODEL_THREADS = BoundedSemaphore(6)
RELABEL_PROCESS_CONTEXT = multiprocessing.get_context("spawn")
LEGACY_OVER_LIMIT_REASON = "题目内容或图片超出模型上限，请人工选择考点"


def _fingerprint(question: Question) -> str:
    value = {"question_text": question.question_text, "options": question.options,
             "assets": question.assets}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _question_changed(question: Question | None, entry: dict) -> bool:
    return (question is None or question.archived_at is not None
            or question.review_revision != entry["revision"]
            or _fingerprint(question) != entry["fingerprint"])


def configured() -> bool:
    settings = get_settings()
    return bool(settings.question_import_s2_enabled and settings.question_import_s2_api_key
                and settings.question_import_s2_base_url.startswith("https://")
                and settings.question_import_s2_model == FLASH_MODEL)


def serialize(job: QuestionRelabelJob, *, is_latest: bool = True) -> dict:
    return {"id": job.id, "status": job.status, "model": job.model,
            "can_resume": (is_latest and job.status in {"failed", "paused"} and configured()
                           and job.failure_code != "usage_unavailable"
                           and job.model == get_settings().question_import_s2_model
                           and job.calls < get_settings().question_relabel_max_calls
                           and job.estimated_cny + MIN_CALL_RESERVE_CNY <= MAX_TEACHER_BUDGET_CNY + 1e-9),
            "total_count": job.total_count, "processed_count": job.processed_count,
            "confirmed_count": job.confirmed_count,
            "updated_count": job.updated_count, "unchanged_count": job.unchanged_count,
            "uncertain_count": job.uncertain_count, "skipped_count": job.skipped_count,
            "stale_count": max(0, job.skipped_count - job.over_limit_count),
            "over_limit_count": job.over_limit_count,
            "unreadable_image_count": job.unreadable_image_count,
            "model_uncertain_count": max(0, job.uncertain_count - job.over_limit_count
                                         - job.unreadable_image_count),
            "calls": job.calls, "unpriced_calls": job.unpriced_calls,
            "budget_cny": job.budget_cny,
            "estimated_cny": job.estimated_cny, "error_message": job.error_message,
            "requested_by": job.requested_by, "created_at": job.created_at,
            "completed_at": job.completed_at}


def _snapshot(question: Question) -> dict:
    return {"item_id": str(question.id), "revision": question.review_revision,
            "fingerprint": _fingerprint(question), "question_text": question.question_text,
            "options": question.options or [],
            "asset_ids": [asset["path"] for asset in (question.assets or [])
                          if isinstance(asset, dict) and isinstance(asset.get("path"), str)]}


def pending_review_count(db: Session, job_id: uuid.UUID) -> int:
    return db.scalar(select(func.count()).select_from(QuestionRelabelResult).where(
        QuestionRelabelResult.job_id == job_id,
        QuestionRelabelResult.status.in_(["suggested", "needs_manual"]))) or 0


def start(db: Session, actor: str, budget_cny: float | None = None,
          supersede_job_id: uuid.UUID | None = None) -> QuestionRelabelJob:
    if not configured():
        raise HTTPException(409, "题库标签模型尚未配置，请先配置批量导入所用的 Flash 模型")
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530054)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530053)"))
    active = db.scalar(select(QuestionRelabelJob.id).where(
        QuestionRelabelJob.status.in_(["queued", "processing"])).limit(1))
    if active is not None:
        raise HTTPException(409, "已有全题库重新打标签任务在运行")
    previous = latest(db)
    if supersede_job_id is not None and (previous is None or supersede_job_id != previous.id):
        raise HTTPException(409, "最新标签任务已变化，请刷新页面后重新确认")
    pending_count = pending_review_count(db, previous.id) if previous else 0
    if pending_count and supersede_job_id != previous.id:
        raise HTTPException(409, f"上一次标签任务仍有 {pending_count} 道待审核题；请继续审核，或明确选择替换旧任务")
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
        budget_cny=budget_cny if budget_cny is not None else get_settings().question_relabel_default_budget_cny,
        created_at=db.scalar(select(func.clock_timestamp())),
    )
    db.add(job)
    db.flush()
    db.add_all(QuestionRelabelResult(
        job_id=job.id, question_id=uuid.UUID(entry["item_id"]),
        snapshot_revision=entry["revision"], snapshot_fingerprint=entry["fingerprint"],
        status="pending",
    ) for entry in questions)
    db.flush()
    prune_history(db)
    return job


def latest(db: Session) -> QuestionRelabelJob | None:
    return db.scalar(select(QuestionRelabelJob).options(
        defer(QuestionRelabelJob.catalog), defer(QuestionRelabelJob.questions)).order_by(
        QuestionRelabelJob.created_at.desc(), QuestionRelabelJob.id.desc()).limit(1))


def prune_history(db: Session, *, as_of: datetime | None = None) -> int:
    """Remove expired or excess historical runs without touching live work."""
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    settings = get_settings()
    now = as_of or db.scalar(select(func.clock_timestamp()))
    cutoff = now - timedelta(days=settings.question_relabel_retention_days)
    jobs = list(db.execute(select(
        QuestionRelabelJob.id, QuestionRelabelJob.created_at, QuestionRelabelJob.status,
    ).order_by(QuestionRelabelJob.created_at.desc(), QuestionRelabelJob.id.desc())))
    candidates = [job_id for index, (job_id, created_at, status) in enumerate(jobs)
                  if index > 0 and status not in {"queued", "processing"}
                  and (created_at < cutoff or index >= settings.question_relabel_history_limit)]
    if not candidates:
        return 0
    late_request_cutoff = now - _lease_duration()
    in_flight = set(db.scalars(select(QuestionRelabelAttempt.job_id).where(
        QuestionRelabelAttempt.job_id.in_(candidates),
        or_(QuestionRelabelAttempt.status == "in_flight",
            and_(QuestionRelabelAttempt.status == "unknown",
                 QuestionRelabelAttempt.finished_at.is_(None),
                 QuestionRelabelAttempt.created_at >= late_request_cutoff))).distinct()))
    removable = [job_id for job_id in candidates if job_id not in in_flight]
    for offset in range(0, len(removable), 500):
        db.execute(delete(QuestionRelabelJob).where(
            QuestionRelabelJob.id.in_(removable[offset:offset + 500])))
    return len(removable)


def require_latest(db: Session, job_id: uuid.UUID) -> None:
    current_id = db.scalar(select(QuestionRelabelJob.id).order_by(
        QuestionRelabelJob.created_at.desc(), QuestionRelabelJob.id.desc()).limit(1))
    if current_id != job_id:
        raise HTTPException(409, "该任务已被新任务取代；历史结果仅供查看，请在最新任务中审核")


def list_jobs(db: Session, *, page: int, page_size: int) -> dict:
    total = db.scalar(select(func.count()).select_from(QuestionRelabelJob)) or 0
    latest_id = db.scalar(select(QuestionRelabelJob.id).order_by(
        QuestionRelabelJob.created_at.desc(), QuestionRelabelJob.id.desc()).limit(1))
    jobs = db.scalars(select(QuestionRelabelJob).options(
        defer(QuestionRelabelJob.catalog), defer(QuestionRelabelJob.questions)).order_by(
        QuestionRelabelJob.created_at.desc(), QuestionRelabelJob.id.desc())
        .offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [serialize(job, is_latest=job.id == latest_id) for job in jobs], "total": total,
            "page": page, "page_size": page_size}


def _same_label_question_ids(job_id: uuid.UUID):
    """Compare the current exam-point labels with this run's frozen AI suggestion."""
    current_point = aliased(ExamPoint)
    frozen = QuestionRelabelJob.catalog[cast(QuestionRelabelResult.suggested_exam_point_id, String)]
    return (select(QuestionRelabelResult.question_id)
            .join(QuestionRelabelJob, QuestionRelabelJob.id == QuestionRelabelResult.job_id)
            .join(Question, Question.id == QuestionRelabelResult.question_id)
            .join(KnowledgePoint, KnowledgePoint.id == Question.main_knowledge_point_id)
            .join(current_point, or_(
                Question.exam_point_id == current_point.id,
                and_(Question.exam_point_id.is_(None), current_point.is_default.is_(True),
                     current_point.knowledge_point_key == KnowledgePoint.code)))
            .where(
                QuestionRelabelResult.job_id == job_id,
                QuestionRelabelResult.suggested_exam_point_id.is_not(None),
                current_point.id == QuestionRelabelResult.suggested_exam_point_id,
                current_point.name == frozen["exam_point_name"].astext,
                KnowledgePoint.code == frozen["main_kp_code"].astext,
                KnowledgePoint.name == frozen["name"].astext,
                Question.grade == frozen["grade"].astext,
                Question.chapter_code == frozen["chapter_code"].astext,
                Question.chapter_name == frozen["chapter_name"].astext,
                Question.section == frozen["section"].astext,
                Question.core_literacy == frozen["core_literacy"].astext))


def list_results(db: Session, job_id: uuid.UUID, *, suggestion: str, readiness: str,
                 comparison: str, status: str, reviewable: bool = False,
                 reviewer_key: str | None = None, draft_filter: str = "all",
                 page: int, page_size: int) -> dict:
    job = db.get(QuestionRelabelJob, job_id)
    if job is None:
        raise HTTPException(404, "标签任务不存在")
    conditions = [QuestionRelabelResult.job_id == job_id]
    if reviewable:
        conditions.append(QuestionRelabelResult.status.in_(("suggested", "needs_manual")))
    if draft_filter == "deferred":
        if reviewer_key is None:
            raise HTTPException(422, "暂缓审核筛选需要登录教师")
        conditions.append(QuestionRelabelResult.question_id.in_(
            select(QuestionRelabelReviewDraft.question_id).where(
                QuestionRelabelReviewDraft.job_id == job_id,
                QuestionRelabelReviewDraft.reviewer_key == reviewer_key,
                QuestionRelabelReviewDraft.decision == "deferred")))
    elif draft_filter != "all":
        raise HTTPException(422, "无效的审核草稿筛选条件")
    if status == "needs_manual":
        conditions.append(QuestionRelabelResult.status == "needs_manual")
    elif status != "all":
        raise HTTPException(422, "无效的处理情况筛选条件")
    if suggestion == "with_suggestion":
        conditions.append(QuestionRelabelResult.suggested_exam_point_id.is_not(None))
    elif suggestion == "without_suggestion":
        conditions.extend((QuestionRelabelResult.status != "pending",
                           QuestionRelabelResult.suggested_exam_point_id.is_(None)))
    elif suggestion != "all":
        raise HTTPException(422, "无效的 AI 建议筛选条件")
    if readiness in {"machine_ready", "raw_answer_only"}:
        conditions.append(QuestionRelabelResult.question_id.in_(
            select(Question.id).where(Question.grading_readiness == readiness)))
    elif readiness != "all":
        raise HTTPException(422, "无效的题目状态筛选条件")
    same_ids_query = _same_label_question_ids(job_id)
    if comparison == "same":
        conditions.append(QuestionRelabelResult.question_id.in_(same_ids_query))
    elif comparison == "different":
        conditions.extend((QuestionRelabelResult.suggested_exam_point_id.is_not(None),
                           QuestionRelabelResult.question_id.not_in(same_ids_query)))
    elif comparison != "all":
        raise HTTPException(422, "无效的标签对比筛选条件")
    total = db.scalar(select(func.count()).select_from(QuestionRelabelResult).where(*conditions)) or 0
    rows = db.scalars(select(QuestionRelabelResult).where(*conditions)
                      .order_by(QuestionRelabelResult.question_id)
                      .offset((page - 1) * page_size).limit(page_size)).all()
    drafts = ({row.question_id: row for row in db.scalars(
        select(QuestionRelabelReviewDraft).where(
            QuestionRelabelReviewDraft.job_id == job_id,
            QuestionRelabelReviewDraft.reviewer_key == reviewer_key,
            QuestionRelabelReviewDraft.question_id.in_([row.question_id for row in rows]))) }
              if rows and reviewer_key is not None else {})
    same_ids = set(db.scalars(same_ids_query.where(
        QuestionRelabelResult.question_id.in_([row.question_id for row in rows])))) if rows else set()
    old_over_limit_entries = ({entry["item_id"]: entry for entry in job.questions}
                              if any(row.uncertainty == LEGACY_OVER_LIMIT_REASON for row in rows) else {})
    items = []
    for row in rows:
        question = db.get(Question, row.question_id)
        status = row.status
        if status in {"suggested", "needs_manual"} and _question_changed(question, {
                "revision": row.snapshot_revision, "fingerprint": row.snapshot_fingerprint}):
            status = "stale"
        current_point = None
        if question is not None:
            current_point = (db.get(ExamPoint, question.exam_point_id) if question.exam_point_id
                             else db.scalar(select(ExamPoint).where(
                                 ExamPoint.knowledge_point_key == question.main_knowledge_point.code,
                                 ExamPoint.is_default.is_(True))))
        frozen = job.catalog.get(str(row.suggested_exam_point_id)) if row.suggested_exam_point_id else None
        items.append({
            "question_id": row.question_id,
            "original_qid": question.original_qid if question else str(row.question_id),
            "question_text": question.question_text if question else "题目已删除",
            "options": question.options if question else None,
            "assets": resolve_assets(question.assets or []) if question else [],
            "grading_readiness": question.grading_readiness if question else None,
            "current_core_literacy": question.core_literacy if question else None,
            "current_labels": ({
                "grade": question.grade,
                "chapter": question.chapter_name,
                "section": question.section,
                "knowledge_point": question.main_knowledge_point.name,
                "exam_point": current_point.name if current_point else None,
                "core_literacy": question.core_literacy,
            } if question else None),
            "current_exam_point_id": current_point.id if current_point else None,
            "current_exam_point_name": current_point.name if current_point else None,
            "current_knowledge_point_name": question.main_knowledge_point.name if question else None,
            "current_path": (" / ".join((question.grade, question.chapter_name, question.section,
                                         question.main_knowledge_point.name, current_point.name))
                             if question and current_point else None),
            "suggested_exam_point_id": row.suggested_exam_point_id,
            "suggested_core_literacy": frozen["core_literacy"] if frozen else None,
            "suggested_labels": ({
                "grade": frozen["grade"],
                "chapter": frozen["chapter_name"],
                "section": frozen["section"],
                "knowledge_point": frozen["name"],
                "exam_point": frozen["exam_point_name"],
                "core_literacy": frozen["core_literacy"],
            } if frozen else None),
            "suggested_exam_point_name": frozen["exam_point_name"] if frozen else None,
            "suggested_path": (" / ".join(frozen[key] for key in
                               ("grade", "chapter_name", "section", "name", "exam_point_name")) if frozen else None),
            "confirmed_exam_point_id": row.confirmed_exam_point_id,
            "comparison": ("unavailable" if row.suggested_exam_point_id is None else
                           "same" if row.question_id in same_ids else "different"),
            "status": status,
            "uncertainty": (("题目已删除或归档，不会重新识别" if question is None or question.archived_at is not None
                             else "题目已变化，旧 AI 建议不能采用；可仅重新识别已变化的题目")
                            if status == "stale" else
                            _over_limit_reason(old_over_limit_entries[str(row.question_id)])
                            if row.uncertainty == LEGACY_OVER_LIMIT_REASON
                            and str(row.question_id) in old_over_limit_entries else row.uncertainty),
            "review_revision": question.review_revision if question else None,
            "draft": ({"selection": drafts[row.question_id].selection,
                       "decision": drafts[row.question_id].decision,
                       "review_revision": drafts[row.question_id].review_revision}
                      if row.question_id in drafts else None),
        })
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def save_review_draft(db: Session, job_id: uuid.UUID, question_id: uuid.UUID,
                      reviewer_key: str, *, selection: dict, decision: str | None,
                      expected_review_revision: int) -> dict:
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    job = db.get(QuestionRelabelJob, job_id)
    if job is None:
        raise HTTPException(404, "标签任务不存在")
    require_latest(db, job_id)
    if job.status in {"queued", "processing"}:
        raise HTTPException(409, "请等待当前 AI 任务结束后再审核")
    result = db.get(QuestionRelabelResult, (job_id, question_id))
    if result is None or result.status not in {"suggested", "needs_manual"}:
        raise HTTPException(409, "该题不在待审核结果中，请刷新工作台")
    question = db.get(Question, question_id)
    if (_question_changed(question, {"revision": result.snapshot_revision,
                                   "fingerprint": result.snapshot_fingerprint})
            or question.review_revision != expected_review_revision):
        raise HTTPException(409, "题目已变化，请刷新工作台或重新打标签")
    exam_point_id = selection.get("examPointId")
    if decision in {"ai", "current", "manual"} and not exam_point_id:
        raise HTTPException(422, "请先选定完整考点")
    if exam_point_id and exam_point_id not in job.catalog:
        raise HTTPException(409, "考点目录已变化，请重新打标签")
    if decision == "deferred" and (selection or exam_point_id):
        raise HTTPException(422, "暂缓审核不能同时选择考点")
    if decision == "ai" and str(result.suggested_exam_point_id) != exam_point_id:
        raise HTTPException(422, "AI 建议考点已变化，请刷新工作台")
    if decision == "current":
        current_point_id = question.exam_point_id
        if current_point_id is None:
            current_point_id = db.scalar(select(ExamPoint.id).where(
                ExamPoint.knowledge_point_key == question.main_knowledge_point.code,
                ExamPoint.is_default.is_(True)))
        if str(current_point_id) != exam_point_id:
            raise HTTPException(409, "题库当前考点已变化，请刷新工作台")
    if decision is None and not selection:
        db.execute(delete(QuestionRelabelReviewDraft).where(
            QuestionRelabelReviewDraft.job_id == job_id,
            QuestionRelabelReviewDraft.reviewer_key == reviewer_key,
            QuestionRelabelReviewDraft.question_id == question_id))
        return {"selection": {}, "decision": None, "review_revision": expected_review_revision}
    values = {"job_id": job_id, "reviewer_key": reviewer_key,
              "question_id": question_id, "review_revision": expected_review_revision,
              "selection": selection, "decision": decision}
    statement = insert(QuestionRelabelReviewDraft).values(**values)
    db.execute(statement.on_conflict_do_update(
        index_elements=["job_id", "reviewer_key", "question_id"],
        set_={"review_revision": expected_review_revision, "selection": selection,
              "decision": decision, "updated_at": func.now()}))
    return {"selection": selection, "decision": decision,
            "review_revision": expected_review_revision}


def confirm_result(db: Session, job_id: uuid.UUID, question_id: uuid.UUID,
                   exam_point_id: uuid.UUID, expected_review_revision: int,
                   actor: str, *, allowed: dict | None = None) -> dict:
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530054)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530053)"))
    job = db.scalar(select(QuestionRelabelJob).where(
        QuestionRelabelJob.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(404, "标签任务不存在")
    require_latest(db, job_id)
    if job.status in {"queued", "processing"}:
        raise HTTPException(409, "请等待当前 AI 任务结束后再确认")
    result = db.scalar(select(QuestionRelabelResult).where(
        QuestionRelabelResult.job_id == job_id,
        QuestionRelabelResult.question_id == question_id).with_for_update())
    if result is None:
        raise HTTPException(404, "该题不在本次任务中")
    if result.status == "confirmed":
        raise HTTPException(409, "该题已确认")
    if result.status not in {"suggested", "needs_manual"}:
        raise HTTPException(409, "该题的建议已过期或尚未生成，请重新打标签")
    question = db.scalar(select(Question).where(Question.id == question_id).with_for_update())
    if (question is None or question.archived_at is not None
            or question.review_revision != result.snapshot_revision
            or question.review_revision != expected_review_revision
            or _fingerprint(question) != result.snapshot_fingerprint):
        raise HTTPException(409, "题目在打标签后已变化，请重新打标签")
    if allowed is None:
        allowed = _allowed_exam_points(db)
    selected = allowed.get(str(exam_point_id))
    point = db.get(ExamPoint, exam_point_id)
    if point is None or selected is None:
        raise HTTPException(422, "请从当前知识点—考点树选择完整、有效的考点")
    frozen = job.catalog.get(str(exam_point_id))
    if (frozen is None or point.name != frozen["exam_point_name"]
            or point.is_default != frozen["is_default"]
            or point.knowledge_point_key != frozen["main_kp_code"]
            or any(selected[key] != frozen[key] for key in (
                "grade", "chapter_code", "chapter_name", "section", "name", "core_competencies"))
            or formal_question_literacy(selected["main_kp_code"]) != frozen["core_literacy"]):
        raise HTTPException(409, "知识点—考点目录已变化，请重新打标签")
    code = selected["main_kp_code"]
    kp = db.scalar(select(KnowledgePoint).where(KnowledgePoint.code == code))
    if kp is None:
        kp = KnowledgePoint(code=code, name=selected["name"],
                            chapter_code=selected["chapter_code"],
                            chapter_name=selected["chapter_name"], section=selected["section"],
                            sort_order=0, core_competencies=selected["core_competencies"])
        db.add(kp)
        db.flush()
    elif (kp.name != selected["name"] or kp.chapter_code != selected["chapter_code"]
          or kp.chapter_name != selected["chapter_name"] or kp.section != selected["section"]
          or kp.core_competencies != selected["core_competencies"]):
        raise HTTPException(409, "知识点目录已变化，请先修复目录")
    before = {"knowledge_point_id": str(question.main_knowledge_point_id),
              "exam_point_id": str(question.exam_point_id) if question.exam_point_id else None,
              "core_literacy": question.core_literacy}
    readiness = question.grading_readiness
    now = datetime.now(timezone.utc)
    question.main_knowledge_point_id = kp.id
    question.exam_point_id = None if point.is_default else point.id
    question.grade = selected["grade"]
    question.chapter_code = selected["chapter_code"]
    question.chapter_name = selected["chapter_name"]
    question.section = selected["section"]
    question.core_literacy = frozen["core_literacy"]
    question.review_revision += 1
    question.reviewed_by = actor
    question.reviewed_at = now
    question.review_history = [*(question.review_history or []), {
        "event_id": str(uuid.uuid4()), "type": "ai_relabel_confirmed", "at": now.isoformat(),
        "reviewer": actor, "model": job.model, "job_id": str(job.id),
        "source": "ai" if result.suggested_exam_point_id == exam_point_id else "manual",
        "before": before,
        "after": {"knowledge_point_id": str(kp.id),
                  "exam_point_id": str(question.exam_point_id) if question.exam_point_id else None,
                  "core_literacy": question.core_literacy},
        "before_revision": result.snapshot_revision, "after_revision": question.review_revision,
    }]
    result.status = "confirmed"
    result.confirmed_exam_point_id = point.id
    result.confirmed_by = actor
    result.confirmed_at = now
    job.confirmed_count += 1
    db.execute(delete(QuestionRelabelReviewDraft).where(
        QuestionRelabelReviewDraft.job_id == job_id,
        QuestionRelabelReviewDraft.question_id == question_id))
    assert question.grading_readiness == readiness
    db.flush()
    return {"question_id": question.id, "exam_point_id": point.id,
            "grading_readiness": readiness, "review_revision": question.review_revision}


def confirm_batch(db: Session, job_id: uuid.UUID,
                  items: list[tuple[uuid.UUID, uuid.UUID, int]], actor: str) -> dict:
    """Apply current choices together while skipping questions with obsolete snapshots."""
    question_ids = [question_id for question_id, _, _ in items]
    if len(question_ids) != len(set(question_ids)):
        raise HTTPException(422, "批量审核中有重复题目")
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530054)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530053)"))
    job = db.scalar(select(QuestionRelabelJob).where(
        QuestionRelabelJob.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(404, "标签任务不存在")
    require_latest(db, job_id)
    if job.status in {"queued", "processing"}:
        raise HTTPException(409, "请等待当前 AI 任务结束后再批量审核")
    results = {row.question_id: row for row in db.scalars(select(QuestionRelabelResult).where(
        QuestionRelabelResult.job_id == job_id,
        QuestionRelabelResult.question_id.in_(question_ids)).with_for_update())}
    questions = {question.id: question for question in db.scalars(select(Question).where(
        Question.id.in_(question_ids)).with_for_update())}
    current_items = []
    skipped = []
    for question_id, exam_point_id, revision in items:
        result = results.get(question_id)
        if result is None:
            raise HTTPException(409, "批量审核包含不属于当前任务的题目，请刷新工作台")
        question = questions.get(question_id)
        if result.status == "stale" or (result.status in {"suggested", "needs_manual"}
                and _question_changed(question, {
                    "revision": result.snapshot_revision,
                    "fingerprint": result.snapshot_fingerprint,
                })):
            skipped.append({"question_id": question_id,
                            "reason": "question_deleted" if question is None or question.archived_at else "question_changed"})
            continue
        if result.status not in {"suggested", "needs_manual"}:
            raise HTTPException(409, "批量审核包含已确认、过期或尚未生成结果的题目，请刷新工作台")
        if question.review_revision != revision:
            raise HTTPException(409, "批量审核包含版本不一致的题目，请刷新工作台")
        current_items.append((question_id, exam_point_id, revision))
    allowed = _allowed_exam_points(db) if current_items else {}
    confirmed = []
    for question_id, exam_point_id, revision in current_items:
        confirmed.append(confirm_result(
            db, job_id, question_id, exam_point_id,
            revision, actor, allowed=allowed))
    return {"confirmed_count": len(confirmed), "skipped_count": len(skipped),
            "skipped": skipped, "items": confirmed}


def resume(db: Session, job_id: uuid.UUID, budget_cny: float | None = None,
           acknowledge_unpriced_calls: bool = False) -> QuestionRelabelJob:
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    job = db.scalar(select(QuestionRelabelJob).where(
        QuestionRelabelJob.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(404, "任务不存在")
    require_latest(db, job_id)
    if job.status not in {"failed", "paused"}:
        raise HTTPException(409, "只能继续失败或暂停的任务")
    if job.failure_code == "usage_unavailable":
        raise HTTPException(409, "模型未返回可核算的 token 用量；请检查模型接口后重新创建任务")
    if job.unpriced_calls and not acknowledge_unpriced_calls:
        raise HTTPException(409, "存在无法核算费用的历史请求，请确认风险后再继续")
    if not configured() or job.model != get_settings().question_import_s2_model:
        raise HTTPException(409, "原任务所用模型已不可用，请检查配置")
    if budget_cny is not None and budget_cny + 1e-9 < job.budget_cny:
        raise HTTPException(422, "继续任务时只能保持或提高估算费用预算")
    resume_budget = budget_cny if budget_cny is not None else job.budget_cny
    if job.calls >= get_settings().question_relabel_max_calls:
        raise HTTPException(409, "模型调用次数已达上限，请联系管理员调整次数配置")
    if job.estimated_cny + MIN_CALL_RESERVE_CNY > resume_budget + 1e-9:
        raise HTTPException(409, "估算费用预算不足，请提高本任务预算后继续")
    if db.scalar(select(QuestionRelabelJob.id).where(
            QuestionRelabelJob.status.in_(["queued", "processing"])).limit(1)) is not None:
        raise HTTPException(409, "已有全题库重新打标签任务在运行")
    job.budget_cny = resume_budget
    job.status = "queued"
    job.error_message = None
    job.failure_code = None
    job.lease_until = None
    job.worker_token = None
    return job


def rerun_changed(db: Session, job_id: uuid.UUID, budget_cny: float | None = None,
                  acknowledge_unpriced_calls: bool = False) -> dict:
    """Append fresh snapshots only for changed, still-active questions in a completed job."""
    db.execute(text("SELECT pg_advisory_xact_lock(530060)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530054)"))
    db.execute(text("SELECT pg_advisory_xact_lock(530053)"))
    job = db.scalar(select(QuestionRelabelJob).where(
        QuestionRelabelJob.id == job_id).with_for_update())
    if job is None:
        raise HTTPException(404, "任务不存在")
    require_latest(db, job_id)
    if job.status != "completed" or job.cursor != job.total_count:
        raise HTTPException(409, "请先完成当前标签任务，再重新识别已变化的题目")
    if db.scalar(select(QuestionRelabelJob.id).where(
            QuestionRelabelJob.status.in_(["queued", "processing"])).limit(1)) is not None:
        raise HTTPException(409, "已有全题库重新打标签任务在运行")
    if not configured() or job.model != get_settings().question_import_s2_model:
        raise HTTPException(409, "原任务所用模型已不可用，请检查配置")
    if job.unpriced_calls and not acknowledge_unpriced_calls:
        raise HTTPException(409, "存在无法核算费用的历史请求，请确认风险后再继续")
    if job.calls >= get_settings().question_relabel_max_calls:
        raise HTTPException(409, "模型调用次数已达上限，请联系管理员调整次数配置")
    if budget_cny is not None and budget_cny + 1e-9 < job.budget_cny:
        raise HTTPException(422, "重新识别时只能保持或提高估算费用预算")
    new_budget = budget_cny if budget_cny is not None else job.budget_cny
    if job.estimated_cny + MIN_CALL_RESERVE_CNY > new_budget + 1e-9:
        raise HTTPException(409, "估算费用预算不足，请提高本任务预算后重试")
    allowed = {point_id: {**point,
                          "core_literacy": formal_question_literacy(point["main_kp_code"])}
               for point_id, point in _allowed_exam_points(db).items()}
    if allowed != job.catalog:
        raise HTTPException(409, "知识点—考点目录已变化，请重新创建全题库标签任务")

    rows = db.scalars(select(QuestionRelabelResult).where(
        QuestionRelabelResult.job_id == job_id,
        QuestionRelabelResult.status.in_(["suggested", "needs_manual", "stale"])
    ).order_by(QuestionRelabelResult.question_id).with_for_update()).all()
    questions = {question.id: question for question in db.scalars(select(Question).where(
        Question.id.in_([row.question_id for row in rows])).with_for_update())}
    snapshots = []
    removed_count = 0
    for row in rows:
        question = questions.get(row.question_id)
        if question is None or question.archived_at is not None:
            removed_count += 1
            continue
        if row.status != "stale" and not _question_changed(question, {
                "revision": row.snapshot_revision, "fingerprint": row.snapshot_fingerprint}):
            continue
        entry = _snapshot(question)
        snapshots.append(entry)
        row.snapshot_revision = entry["revision"]
        row.snapshot_fingerprint = entry["fingerprint"]
        row.status = "pending"
        row.suggested_exam_point_id = None
        row.suggested_question_type = None
        row.suggested_difficulty = None
        row.uncertainty = None
        db.execute(delete(QuestionRelabelReviewDraft).where(
            QuestionRelabelReviewDraft.job_id == job_id,
            QuestionRelabelReviewDraft.question_id == row.question_id))
    if not snapshots:
        raise HTTPException(409, "没有仍在题库中且已变化的待审核题；已删除的题不会重新识别")
    job.questions = [*job.questions, *snapshots]
    job.total_count += len(snapshots)
    job.budget_cny = new_budget
    job.status = "queued"
    job.completed_at = None
    job.error_message = None
    job.failure_code = None
    job.lease_until = None
    job.worker_token = None
    return {"job": job, "rerun_count": len(snapshots), "removed_count": removed_count}


def _over_limit_reason(entry: dict) -> str:
    image_count = len(entry["asset_ids"])
    if image_count > MAX_IMAGES_PER_GROUP:
        return (f"这道题有 {image_count} 张题图，超过单题 {MAX_IMAGES_PER_GROUP} 张的上限；"
                "系统未对这道题调用 AI。请核对并整理题图，再仅重新识别已变化题；也可人工选择考点")
    character_count = len(json.dumps(entry, ensure_ascii=False))
    return (f"这道题的内容长度为 {character_count} 字符，超过单题 {MAX_GROUP_CHARACTERS} 字符的上限；"
            "系统未对这道题调用 AI。请整理题目，再仅重新识别已变化题；也可人工选择考点")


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


def _record_suggestions(db: Session, job: QuestionRelabelJob, group: list[dict],
                        suggestions: list[dict], missing_images: set[str]) -> None:
    """Persist AI proposals without touching any question or its pool state."""
    entries = {entry["item_id"]: entry for entry in group}
    for suggestion in suggestions:
        item_id = suggestion["item_id"]
        entry = entries[item_id]
        result = db.get(QuestionRelabelResult, (job.id, uuid.UUID(item_id)))
        if result is None:
            raise ValueError("标签结果记录不存在")
        point_id = suggestion["main_exam_point_id"]
        if point_id is not None:
            result.suggested_exam_point_id = uuid.UUID(point_id)
        question = db.get(Question, uuid.UUID(item_id))
        if _question_changed(question, entry):
            result.status = "stale"
            result.uncertainty = "题目在任务期间被修改或归档，请重新打标签"
            job.skipped_count += 1
            continue
        if item_id in missing_images or point_id is None:
            result.status = "needs_manual"
            result.uncertainty = ("题图不可读取，请人工核对" if item_id in missing_images
                                  else suggestion.get("uncertainty") or "模型无法确定考点")
            job.uncertain_count += 1
            if item_id in missing_images:
                job.unreadable_image_count += 1
            continue
        frozen = job.catalog[point_id]
        result.status = "suggested"
        if (question.main_knowledge_point.code == frozen["main_kp_code"]
                and question.exam_point_id == (None if frozen["is_default"] else uuid.UUID(point_id))
                and question.grade == frozen["grade"]
                and question.chapter_code == frozen["chapter_code"]
                and question.chapter_name == frozen["chapter_name"]
                and question.section == frozen["section"]
                and question.core_literacy == frozen["core_literacy"]):
            job.unchanged_count += 1
        else:
            job.updated_count += 1
    job.processed_count += len(group)


def _group_completed(db: Session, job: QuestionRelabelJob, group: list[dict]) -> bool:
    ids = [uuid.UUID(entry["item_id"]) for entry in group]
    statuses = list(db.scalars(select(QuestionRelabelResult.status).where(
        QuestionRelabelResult.job_id == job.id,
        QuestionRelabelResult.question_id.in_(ids))))
    return len(statuses) == len(ids) and all(status != "pending" for status in statuses)


def _advance_completed_groups(db: Session, job: QuestionRelabelJob) -> None:
    """Skip successful groups persisted after an earlier parallel group failed."""
    while job.cursor < job.total_count:
        try:
            group, end = _next_group(job.questions, job.cursor)
        except ValueError:
            break
        if not _group_completed(db, job, group):
            break
        job.cursor = end


def _parallel_group_count(job: QuestionRelabelJob) -> int:
    settings = get_settings()
    budget_room = max(0, int((job.budget_cny - job.estimated_cny + 1e-9) / MIN_CALL_RESERVE_CNY))
    return max(0, min(settings.question_relabel_parallel_groups,
                      settings.question_relabel_max_calls - job.calls, budget_room))


def _lease_duration() -> timedelta:
    settings = get_settings()
    return timedelta(seconds=max(settings.question_import_s2_timeout_seconds,
                                 settings.question_relabel_round_timeout_seconds) + 120)


def _extend_lease(job_id: uuid.UUID, worker_token: uuid.UUID) -> bool:
    with SessionLocal() as db:
        job = db.scalar(select(QuestionRelabelJob).where(
            QuestionRelabelJob.id == job_id).with_for_update())
        if job is None or job.status != "processing" or job.worker_token != worker_token:
            return False
        job.lease_until = datetime.now(timezone.utc) + _lease_duration()
        db.commit()
        return True


def _settle_attempt(db: Session, job: QuestionRelabelJob,
                    attempt_id: uuid.UUID, outcome: dict) -> None:
    attempt = db.get(QuestionRelabelAttempt, attempt_id)
    if attempt is None or attempt.status not in {"in_flight", "unknown"}:
        return
    was_unknown = attempt.status == "unknown"
    cost = outcome["cost"] if outcome["error"] is None else outcome["failed_call_cost"]
    if not outcome["requested"]:
        job.calls -= 1
        if was_unknown:
            job.unpriced_calls -= 1
        attempt.status = "not_sent"
    elif cost is not None:
        job.estimated_cny = round(job.estimated_cny + cost, 6)
        if was_unknown:
            job.unpriced_calls -= 1
        attempt.status = "accounted"
        attempt.estimated_cny = cost
    elif not was_unknown:
        job.unpriced_calls += 1
        attempt.status = "unknown"
    attempt.finished_at = datetime.now(timezone.utc)


def _future_outcome(future: Future) -> dict:
    try:
        return future.result()
    except BaseException:
        logger.exception("question relabel model thread failed unexpectedly")
        return {"suggestions": [], "missing": set(), "cost": None,
                "error": "标签任务处理失败，请检查服务端日志", "requested": True,
                "usage_unavailable": False, "failed_call_cost": None}


def _settle_late_attempt(job_id: uuid.UUID, attempt_id: uuid.UUID, future: Future) -> None:
    outcome = _future_outcome(future)
    try:
        with SessionLocal() as db:
            job = db.scalar(select(QuestionRelabelJob).where(
                QuestionRelabelJob.id == job_id).with_for_update())
            if job is not None:
                _settle_attempt(db, job, attempt_id, outcome)
                db.commit()
    except Exception:
        logger.exception("question relabel late usage settlement failed for job %s", job_id)


def _model_group_child(group: list[dict], allowed: dict, sender, worker=None) -> None:
    """The spawned child owns the HTTP request; it never receives a DB session."""
    try:
        sender.send((worker or _run_group)(group, allowed))
    finally:
        sender.close()


class _ModelGroupFuture(Future):
    def __init__(self, process: multiprocessing.Process):
        super().__init__()
        self.process = process
        self.stop_requested = Event()

    def stop(self) -> None:
        if not self.done():
            self.stop_requested.set()
            if self.process.is_alive():
                try:
                    self.process.terminate()
                except ProcessLookupError:
                    pass


def _reap_model_process(process: multiprocessing.Process) -> None:
    process.join(timeout=1)
    if process.is_alive():
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        process.join(timeout=1)
    if process.is_alive():
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.join(timeout=1)
    if process.is_alive():
        logger.error("question relabel model process %s did not exit", process.pid)


def _model_process_start_failed() -> Future:
    RELABEL_MAX_MODEL_THREADS.release()
    logger.exception("question relabel model process could not start")
    future: Future = Future()
    future.set_result({"suggestions": [], "missing": set(), "cost": None,
                       "error": "模型调用进程无法启动，请检查服务端日志", "requested": False,
                       "usage_unavailable": False, "failed_call_cost": None})
    return future


def _start_model_group(group: list[dict], allowed: dict, *, worker=None) -> Future:
    try:
        receiver, sender = RELABEL_PROCESS_CONTEXT.Pipe(duplex=False)
    except Exception:
        return _model_process_start_failed()
    try:
        process = RELABEL_PROCESS_CONTEXT.Process(
            target=_model_group_child, args=(group, allowed, sender, worker),
            name="question-relabel-model", daemon=True)
    except Exception:
        receiver.close()
        sender.close()
        return _model_process_start_failed()
    future = _ModelGroupFuture(process)
    try:
        process.start()
    except Exception:
        receiver.close()
        sender.close()
        return _model_process_start_failed()
    sender.close()

    def collect() -> None:
        outcome = None
        error = None
        try:
            while not future.stop_requested.is_set():
                if receiver.poll(0.1):
                    outcome = receiver.recv()
                    break
                if not process.is_alive():
                    if receiver.poll(0.1):
                        outcome = receiver.recv()
                    break
            if future.stop_requested.is_set():
                outcome = None
            if outcome is None:
                outcome = {"suggestions": [], "missing": set(), "cost": None,
                           "error": "模型请求中断，请确认费用风险后继续任务", "requested": True,
                           "usage_unavailable": False, "failed_call_cost": None}
        except (EOFError, OSError):
            outcome = {"suggestions": [], "missing": set(), "cost": None,
                       "error": "模型请求中断，请确认费用风险后继续任务", "requested": True,
                       "usage_unavailable": False, "failed_call_cost": None}
        except BaseException as exc:
            error = exc
        finally:
            receiver.close()
            _reap_model_process(process)
            RELABEL_MAX_MODEL_THREADS.release()
            if error is None:
                future.set_result(outcome)
            else:
                future.set_exception(error)

    try:
        Thread(target=collect, name="question-relabel-result", daemon=True).start()
    except RuntimeError:
        future.stop()
        receiver.close()
        _reap_model_process(process)
        RELABEL_MAX_MODEL_THREADS.release()
        logger.exception("question relabel result collector could not start")
        future.set_result({"suggestions": [], "missing": set(), "cost": None,
                           "error": "模型结果读取线程无法启动，请确认费用风险后继续任务", "requested": True,
                           "usage_unavailable": False, "failed_call_cost": None})
    return future


def _run_group(group: list[dict], allowed: dict) -> dict:
    """Run one independent model request without sharing a DB session or provider."""
    provider = None
    requested = False
    usage_unavailable = False
    try:
        provider = QwenExamPointProvider()
        images, missing = _images(group)
        requested = True
        suggestions, meta = provider.suggest(group, allowed, images)
        suggestions = validate_exam_suggestions({"suggestions": suggestions}, group, allowed)
        cost = meta.get("estimated_cny")
        if cost is None:
            usage_unavailable = True
            raise ValueError("模型未返回可核算的费用，任务已停止")
    except (ImportProblem, ValueError) as exc:
        error = str(exc)
        suggestions, cost, missing = [], None, set()
    except Exception:
        logger.exception("question relabel group failed")
        error = "标签任务处理失败，请检查服务端日志"
        suggestions, cost, missing = [], None, set()
    else:
        error = None
    raw = provider.last_response if provider is not None else None
    usage = raw.get("usage") if isinstance(raw, dict) else None
    return {"suggestions": suggestions, "missing": missing, "cost": cost,
            "error": error, "requested": requested,
            "usage_unavailable": usage_unavailable or raw is not None and _text_cost(usage or {}) is None,
            "failed_call_cost": _text_cost(usage or {}) if error and usage else None}


def process_one() -> bool:
    """Process up to three bounded groups concurrently without holding DB locks over model calls."""
    with SessionLocal() as db:
        stale = db.scalar(select(QuestionRelabelJob).where(
            QuestionRelabelJob.status == "processing",
            QuestionRelabelJob.lease_until < datetime.now(timezone.utc),
        ).with_for_update(skip_locked=True).limit(1))
        if stale is not None:
            for attempt in db.scalars(select(QuestionRelabelAttempt).where(
                    QuestionRelabelAttempt.job_id == stale.id,
                    QuestionRelabelAttempt.worker_token == stale.worker_token,
                    QuestionRelabelAttempt.status == "in_flight").with_for_update()):
                attempt.status = "unknown"
                stale.unpriced_calls += 1
            stale.status = "failed"
            stale.error_message = "任务中断，请点击继续；最多三个在途分组可能重复产生模型费用"
            stale.lease_until = None
            stale.worker_token = None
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
        _advance_completed_groups(db, job)
        if job.cursor >= job.total_count:
            job.status = "completed"
            job.completed_at = datetime.now(timezone.utc)
            db.commit()
            return True
        parallel_count = _parallel_group_count(job)
        if parallel_count == 0:
            job.status = "paused"
            job.error_message = "模型调用次数或估算费用预算已达到上限"
            db.commit()
            return True
        planned: list[tuple[list[dict], int]] = []
        cursor = job.cursor
        for _ in range(parallel_count):
            if cursor >= job.total_count:
                break
            try:
                group, end = _next_group(job.questions, cursor)
            except ValueError:
                if planned:
                    break
                # Oversized questions need manual review but must not block later groups.
                entry = job.questions[cursor]
                result = db.get(QuestionRelabelResult, (job.id, uuid.UUID(entry["item_id"])))
                question = db.get(Question, uuid.UUID(entry["item_id"]))
                changed = _question_changed(question, entry)
                if result is not None:
                    result.status = "stale" if changed else "needs_manual"
                    result.uncertainty = ("题目在任务期间被修改或归档，请重新打标签" if changed
                                          else _over_limit_reason(entry))
                if not changed:
                    job.uncertain_count += 1
                    job.over_limit_count += 1
                job.skipped_count += 1
                job.processed_count += 1
                job.cursor += 1
                if job.cursor == job.total_count:
                    job.status = "completed"
                    job.completed_at = datetime.now(timezone.utc)
                db.commit()
                return True
            if _group_completed(db, job, group):
                break
            planned.append((group, end))
            cursor = end
        if not planned:
            # _advance_completed_groups normally consumes this case.
            db.commit()
            return True
        acquired_slots = 0
        for _ in planned:
            if not RELABEL_MAX_MODEL_THREADS.acquire(blocking=False):
                for _ in range(acquired_slots):
                    RELABEL_MAX_MODEL_THREADS.release()
                job.status = "failed"
                job.error_message = "模型请求名额暂时繁忙，请稍后点击继续上次任务"
                db.commit()
                return True
            acquired_slots += 1
        job_id = job.id
        start_cursor = job.cursor
        allowed = job.catalog
        worker_token = uuid.uuid4()
        attempt_ids = []
        for _group, _end in planned:
            attempt_id = uuid.uuid4()
            db.add(QuestionRelabelAttempt(
                id=attempt_id, job_id=job_id, worker_token=worker_token,
                status="in_flight"))
            attempt_ids.append(attempt_id)
        job.calls += len(attempt_ids)
        job.status = "processing"
        job.worker_token = worker_token
        job.lease_until = datetime.now(timezone.utc) + _lease_duration()
        try:
            db.commit()
        except Exception:
            for _ in range(acquired_slots):
                RELABEL_MAX_MODEL_THREADS.release()
            raise

    futures = [_start_model_group(group, allowed) for group, _ in planned]
    deadline = time.monotonic() + get_settings().question_relabel_round_timeout_seconds
    while not all(future.done() for future in futures):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        wait(futures, timeout=min(RELABEL_HEARTBEAT_SECONDS, remaining))
        if not all(future.done() for future in futures) and time.monotonic() < deadline:
            try:
                _extend_lease(job_id, worker_token)
            except Exception:
                logger.exception("question relabel lease extension failed for job %s", job_id)
    timed_out = not all(future.done() for future in futures)
    if timed_out:
        for future in futures:
            if not future.done() and isinstance(future, _ModelGroupFuture):
                future.stop()
        wait(futures, timeout=4)
    outcomes = [_future_outcome(future) if future.done() else {
        "suggestions": [], "missing": set(), "cost": None,
        "error": "单轮模型请求超时，请确认费用风险后继续任务", "requested": True,
        "usage_unavailable": False, "failed_call_cost": None,
    } for future in futures]
    if timed_out:
        for attempt_id, future in zip(attempt_ids, futures):
            if not future.done():
                future.add_done_callback(lambda completed, attempt_id=attempt_id:
                                         _settle_late_attempt(job_id, attempt_id, completed))

    # Record known usage even if this run lost its lease. A late result must not
    # change question labels or the current run's status.
    with SessionLocal() as db:
        job = db.scalar(select(QuestionRelabelJob).where(
            QuestionRelabelJob.id == job_id).with_for_update())
        if job is None:
            return True
        for attempt_id, outcome in zip(attempt_ids, outcomes):
            _settle_attempt(db, job, attempt_id, outcome)
        db.commit()

    with SessionLocal() as db:
        job = db.scalar(select(QuestionRelabelJob).where(
            QuestionRelabelJob.id == job_id).with_for_update())
        if (job is None or job.status != "processing" or job.cursor != start_cursor
                or job.worker_token != worker_token):
            return True
        first_error = None
        try:
            for (group, _), outcome in zip(planned, outcomes):
                if outcome["error"]:
                    first_error = first_error or outcome["error"]
                    continue
                _record_suggestions(db, job, group, outcome["suggestions"], outcome["missing"])
            db.flush()
            _advance_completed_groups(db, job)
            if first_error:
                job.status = "failed"
                job.failure_code = ("usage_unavailable" if any(
                    outcome["usage_unavailable"] for outcome in outcomes) else None)
                job.error_message = (
                    "模型未返回可核算的 token 用量；请检查接口后重新创建任务"
                    if job.failure_code == "usage_unavailable" else
                    "单轮模型请求超时；未返回的请求费用暂无法核算，请确认风险后继续"
                    if timed_out else first_error)
            elif job.cursor == job.total_count:
                job.status = "completed"
                job.completed_at = datetime.now(timezone.utc)
                job.error_message = None
            elif _parallel_group_count(job) == 0:
                job.status = "paused"
                job.error_message = "模型调用次数或估算费用预算已达到上限"
            else:
                job.status = "queued"
                job.error_message = None
            job.lease_until = None
            job.worker_token = None
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("question relabel apply failed for job %s", job_id)
            with SessionLocal() as failure_db:
                failed = failure_db.scalar(select(QuestionRelabelJob).where(
                    QuestionRelabelJob.id == job_id).with_for_update())
                if (failed is not None and failed.status == "processing"
                        and failed.worker_token == worker_token):
                    failed.status = "failed"
                    failed.error_message = "标签结果写入失败，请检查服务端日志"
                    failed.lease_until = None
                    failed.worker_token = None
                    failure_db.commit()
    return True
