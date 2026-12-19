"""Transactional formal import of teacher approved S5 candidates."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import exists, or_, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    ExamPoint, KnowledgePoint, Question, QuestionImportAuditEvent, QuestionImportBatch,
    QuestionImportCommit, QuestionImportItem,
)
from app.schemas.question_import_s6 import S6CommitRequest, S6PreflightRequest
from app.schemas.questions import QuestionReviewRequest
from app.services.knowledge_catalog import formal_kp, formal_question_literacy
from app.services.question_import import (
    ImportProblem, OWNER_SCOPE, content_fingerprint, import_batch_expired,
    require_unexpired_import_batch,
)
from app.services.question_import import _purge_files
from app.services.question_import_s3_images import discard_unmatched_images, image_bytes
from app.services.question_import_s3_review import list_review_issues
from app.services.question_import_s4_review import read_catalog_review
from app.services.question_import_s5_review import read_item_reviews
from app.services.question_import_s6_preflight import preflight_commit
from app.services.question_review import promote_question


logger = logging.getLogger(__name__)


def _has_formal_question(db: Session, batch_id: uuid.UUID) -> bool:
    return db.scalar(select(Question.id).where(or_(
        Question.import_batch_id == batch_id,
        Question.import_item_id.in_(select(QuestionImportItem.id).where(
            QuestionImportItem.batch_id == batch_id)),
    )).limit(1)) is not None


def _request_signature(request: S6CommitRequest) -> str:
    rows = sorted((str(row.item_id), row.expected_revision, str(row.question_event_id))
                  for row in request.items)
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def _source_file(batch: QuestionImportBatch, payload: dict[str, Any]) -> str:
    source = payload.get("source") or {}
    file_id = source.get("file_id")
    for row in batch.files or []:
        if row.get("file_id") == file_id:
            return str(row.get("original_name") or f"bulk-import:{batch.id}")
    return f"bulk-import:{batch.id}"


def _copy_assets(db: Session, batch_id: uuid.UUID, item: QuestionImportItem,
                 created: list[Path]) -> list[dict[str, str]]:
    target_dir = get_settings().teacher_asset_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    output = []
    for raw_id in ((item.payload or {}).get("content") or {}).get("asset_ids") or []:
        asset_id = uuid.UUID(str(raw_id))
        data = image_bytes(db, batch_id, asset_id)
        filename = f"{uuid.uuid5(batch_id, str(asset_id)).hex}.png"
        target = target_dir / filename
        try:
            with target.open("xb") as file:
                created.append(target)
                file.write(data)
        except FileExistsError:
            if hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(data).digest():
                raise ImportProblem("ASSET_CONFLICT", "正式题图文件冲突，请联系管理员", 409)
        output.append({"path": f"assets/teacher/{filename}"})
    return output


def _answer_event(db: Session, batch_id: uuid.UUID, item_id: uuid.UUID,
                  question_event_id: uuid.UUID) -> QuestionImportAuditEvent:
    question_event = db.get(QuestionImportAuditEvent, question_event_id)
    if question_event is None or question_event.batch_id != batch_id or question_event.item_id != item_id:
        raise ImportProblem("REVIEW_CHANGED", "教师审核记录已变化，请刷新后重试", 409)
    events = db.scalars(select(QuestionImportAuditEvent).where(
        QuestionImportAuditEvent.batch_id == batch_id,
        QuestionImportAuditEvent.item_id == item_id,
        QuestionImportAuditEvent.kind == "answer",
    ).order_by(QuestionImportAuditEvent.created_at.desc(), QuestionImportAuditEvent.id.desc()))
    event = next((row for row in events
                  if row.detail.get("action_id") == question_event.detail.get("action_id")), None)
    if (event is None or event.detail.get("action_id") != question_event.detail.get("action_id")
            or event.signature != question_event.signature
            or event.candidate_revision != question_event.candidate_revision):
        raise ImportProblem("REVIEW_CHANGED", "答案审核记录已变化，请刷新后重试", 409)
    return event


def _discard_after_last_commit(db: Session, batch_id: uuid.UUID) -> None:
    try:
        discard_unmatched_images(db, batch_id, only_after_all_imported=True)
        db.commit()
    except ImportProblem as exc:
        db.rollback()
        # A concurrent explicit completion or expiry already owns file cleanup.
        if exc.code not in {"COMMIT_CONFLICT", "FILE_EXPIRED"}:
            raise


def try_auto_complete_import_batch(db: Session, batch_id: uuid.UUID) -> dict[str, Any]:
    completion = None
    try:
        completion = complete_import_batch(db, batch_id, automatic=True)
    except Exception:
        # Formal questions have already been committed; report their success.
        db.rollback()
        logger.exception("Automatic completion failed for import batch %s", batch_id)
    batch = db.get(QuestionImportBatch, batch_id)
    return {"batch_status": batch.status,
            "cleanup_pending": completion["cleanup_pending"] if completion else
            batch.status in {"completed", "completed_with_unassigned"} and batch.files_purged_at is None}


def reconcile_ready_import_batches(db: Session) -> int:
    """Finish already committed batches left open before automatic completion existed."""
    batch_ids = list(db.scalars(select(QuestionImportBatch.id).where(
        QuestionImportBatch.owner_scope == OWNER_SCOPE,
        QuestionImportBatch.status.in_(("review_pending", "completed", "completed_with_unassigned")),
        QuestionImportBatch.files_purged_at.is_(None),
        or_(
            exists(select(Question.id).where(Question.import_batch_id == QuestionImportBatch.id)),
            exists(select(Question.id).join(
                QuestionImportItem, Question.import_item_id == QuestionImportItem.id,
            ).where(QuestionImportItem.batch_id == QuestionImportBatch.id)),
        ),
    ).order_by(QuestionImportBatch.created_at, QuestionImportBatch.id).limit(100)))
    completed = 0
    for batch_id in batch_ids:
        try:
            result = try_auto_complete_import_batch(db, batch_id)
            completed += result["batch_status"] in {"completed", "completed_with_unassigned"}
        except Exception:
            logger.exception("Could not reconcile import batch %s", batch_id)
        finally:
            db.rollback()
    return completed


def commit_import(db: Session, batch_id: uuid.UUID, request: S6CommitRequest, *,
                  operation_signature: str | None = None) -> dict[str, Any]:
    """Commit the selected set once, with fresh checks under catalog and candidate locks."""
    signature = operation_signature or _request_signature(request)
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    prior = db.scalar(select(QuestionImportCommit).where(
        QuestionImportCommit.batch_id == batch_id,
        QuestionImportCommit.operation_id == request.operation_id,
    ))
    if prior:
        if prior.request_signature != signature:
            raise ImportProblem("OPERATION_CONFLICT", "同一操作编号对应不同题目清单", 409)
        if batch.status == "review_pending" and batch.files_purged_at is None:
            _discard_after_last_commit(db, batch_id)
        return {**prior.result, "replayed": True,
                **try_auto_complete_import_batch(db, batch_id)}

    require_unexpired_import_batch(batch)
    ids = [row.item_id for row in request.items]
    locked = {item.id: item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id, QuestionImportItem.id.in_(ids),
    ).order_by(QuestionImportItem.id).with_for_update())}
    # Existing catalog writers use INSERT/UPDATE on questions. This lock serializes
    # the final duplicate check with those writes, including concurrent S6 commits.
    db.execute(text("LOCK TABLE questions IN SHARE ROW EXCLUSIVE MODE"))
    check = preflight_commit(db, batch_id, S6PreflightRequest(items=request.items))
    if check["summary"]["blocked"]:
        raise ImportProblem("S6_COMMIT_BLOCKED", "所选题目有阻断项，本次没有入库", 409,
                            details=check["items"])
    rows_by_id = {row["item_id"]: row for row in check["items"]}
    kp_by_code = {kp.code: kp for kp in db.scalars(select(KnowledgePoint))}
    created_files: list[Path] = []
    saved: list[dict[str, Any]] = []
    try:
        for selection in request.items:
            item = locked[selection.item_id]
            payload = item.payload or {}
            content = payload["content"]
            tags = payload["tags"]
            kp_code = tags["main_kp_code"]
            kp = kp_by_code.get(kp_code)
            if kp is None:
                canonical = formal_kp(kp_code)
                kp = KnowledgePoint(code=kp_code, name=canonical["name"],
                                    chapter_code=canonical["chapter_code"],
                                    chapter_name=canonical["chapter_name"], section=canonical["section"],
                                    sort_order=canonical.get("order", 0),
                                    mastery_level=canonical.get("mastery_level"),
                                    core_competencies=canonical["core_competencies"],
                                    curriculum_basis=canonical.get("curriculum_basis"))
                db.add(kp)
                db.flush()
                kp_by_code[kp_code] = kp
            exam_point_id = tags.get("exam_point_id")
            exam_point = db.get(ExamPoint, uuid.UUID(exam_point_id)) if exam_point_id else db.scalar(
                select(ExamPoint).where(ExamPoint.knowledge_point_key == kp_code, ExamPoint.is_default))
            if exam_point is None or exam_point.knowledge_point_key != kp_code:
                raise ImportProblem("TAG_OUT_OF_SCOPE", "主属考点已变化，请重新选择", 409)
            assets = _copy_assets(db, batch_id, item, created_files)
            selected_answer = next((row.get("text") for row in payload.get("answers") or []
                                    if row.get("answer_id") == payload.get("selected_answer_id")), None)
            route = rows_by_id[str(item.id)]["route"]
            question = Question(
                id=uuid.uuid4(), original_qid=f"bulk.{batch_id.hex}.{item.id.hex}",
                schema_version="question-v1", chapter_code=kp.chapter_code,
                chapter_name=kp.chapter_name, grade=tags["grade"], section=tags["section"],
                question_type=tags["question_type"], difficulty=tags["difficulty"],
                main_knowledge_point_id=kp.id, question_text=content["question_text"],
                exam_point_id=exam_point.id,
                options=content["options"], correct_answer=None,
                reference_answer_raw=selected_answer or "", answer_match_type=None,
                answer_normalization_rule={}, solution=None, wrong_analysis=None,
                estimated_score_rate=None, core_literacy=formal_question_literacy(kp_code),
                is_required=tags["is_required"], has_image=bool(assets),
                has_equation=any(mark in content["question_text"] for mark in ("$", "\\(", "\\[")),
                assets=assets, source_file=_source_file(batch, payload),
                source_question_number=item.ordinal,
                content_fingerprint=content_fingerprint(content["question_text"], content["options"], assets),
                exact_fingerprint_v2=rows_by_id[str(item.id)]["fingerprint"],
                import_batch_id=batch_id, import_item_id=item.id,
                source_review_status="reviewed", grading_readiness="raw_answer_only",
                import_status="reviewed", import_issues=["answer_items_not_structured"] if route == "library_only" else [],
                review_revision=1, review_history=[{
                    "type": "s6_import", "operation_id": str(request.operation_id),
                    "question_event_id": str(selection.question_event_id), "route": route,
                    "candidate_revision": item.revision,
                }],
            )
            db.add(question)
            db.flush()
            if route == "direct_pool":
                answer_event = _answer_event(db, batch_id, item.id, selection.question_event_id)
                promote_question(db, question.id, QuestionReviewRequest(
                    expected_review_revision=1,
                    review_note="S5 教师确认后正式入池",
                    items=answer_event.detail["review_items"],
                ), reviewer_name=OWNER_SCOPE)
            now = datetime.now(timezone.utc).isoformat()
            item.payload = {**payload, "imported_question_id": str(question.id),
                            "imported_at": now, "import_operation_id": str(request.operation_id)}
            db.add(QuestionImportAuditEvent(
                batch_id=batch_id, item_id=item.id, kind="commit", decision="committed",
                candidate_revision=item.revision, signature=signature,
                detail={"operation_id": str(request.operation_id), "question_id": str(question.id),
                        "question_event_id": str(selection.question_event_id), "route": route},
                actor_scope=OWNER_SCOPE,
            ))
            saved.append({"item_id": str(item.id), "question_id": str(question.id),
                          "route": route, "grading_readiness": question.grading_readiness})
        result = {"batch_id": str(batch_id), "operation_id": str(request.operation_id),
                  "count": len(saved), "items": saved, "replayed": False}
        db.add(QuestionImportCommit(batch_id=batch_id, operation_id=request.operation_id,
                                    request_signature=signature, result=result))
        require_unexpired_import_batch(batch)
        db.commit()
    except Exception:
        db.rollback()
        for path in created_files:
            path.unlink(missing_ok=True)
        raise
    # The commit is durable before temporary files are removed. A retry of the
    # same operation safely resumes this cleanup if it was interrupted.
    _discard_after_last_commit(db, batch_id)
    return {**result, **try_auto_complete_import_batch(db, batch_id)}


def complete_import_batch(db: Session, batch_id: uuid.UUID, *, automatic: bool = False) -> dict[str, Any] | None:
    """Close a reviewed batch and release temporary files when its work is resolved."""
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.status not in {"review_pending", "completed", "completed_with_unassigned"}:
        if automatic:
            return None
        raise ImportProblem("COMMIT_CONFLICT", "当前批次不能完成", 409)
    if batch.status == "review_pending":
        if import_batch_expired(batch):
            if automatic:
                return None
            require_unexpired_import_batch(batch)
        if automatic and not _has_formal_question(db, batch_id):
            return None
        s3 = (batch.checkpoint or {}).get("s3") or {}
        if (batch.stage != "s2_completed"
                or (s3.get("global_dedupe") or {}).get("status") != "completed"
                or (batch.source_mode == "separate"
                    and (s3.get("separate_answers") or {}).get("status") != "completed")
                or any((s3.get(task) or {}).get("status") in {"queued", "processing"}
                       for task in ("answer_model_matching", "answer_generation", "labels"))):
            if automatic:
                return None
            raise ImportProblem("COMMIT_CONFLICT", "识别、去重或标签任务尚未结束，不能完成批次", 409)
        items = list(db.scalars(select(QuestionImportItem).where(
            QuestionImportItem.batch_id == batch_id,
        ).order_by(QuestionImportItem.ordinal)))
        reviews = {row["item_id"]: row for row in read_item_reviews(db, batch_id)["items"]}
        catalog = {row["item_id"]: row for row in read_catalog_review(db, batch_id)["items"]}
        unresolved = []
        for item in items:
            payload = item.payload or {}
            if item.is_fake or payload.get("teacher_deleted_at") or payload.get("imported_question_id"):
                continue
            review = reviews.get(str(item.id))
            skipped = catalog.get(str(item.id))
            if review and review["valid"] and review["decision"] == "rejected":
                continue
            if (payload.get("teacher_decision") == "skipped_duplicate" and skipped
                    and not skipped["candidate_stale"] and not skipped["catalog_stale"]
                    and any(match["decision"] == "skip_existing" and not match["catalog_stale"]
                            for match in skipped["matches"])):
                continue
            unresolved.append({"item_id": str(item.id), "ordinal": item.ordinal,
                               "reason": "题目仍待审核或已审核但未正式提交"})
        if unresolved:
            if automatic:
                return None
            raise ImportProblem("S6_BATCH_INCOMPLETE", "还有候选题未处理，本批次不能完成", 409,
                                details=unresolved)
        issues = list_review_issues(db, batch_id)
        open_issues = sum(row["kind"] != "fragment" and not (row.get("handling") or {}).get("valid")
                          for row in issues)
        linked_assets = {str(asset_id) for item in items if not (item.payload or {}).get("teacher_deleted_at")
                         for asset_id in (((item.payload or {}).get("content") or {}).get("asset_ids") or [])}
        image_assets = ((((batch.checkpoint or {}).get("s3") or {}).get("images") or {}).get("assets") or [])
        unassigned_images = sum(str(asset.get("asset_id")) not in linked_assets
                                and not asset.get("duplicate_of_kept_image") for asset in image_assets)
        if automatic and (open_issues or unassigned_images):
            return None
        batch.status = "completed_with_unassigned" if open_issues or unassigned_images else "completed"
        batch.stage = "s6_completed"
        db.add(QuestionImportAuditEvent(
            batch_id=batch_id, item_id=None, kind="complete", decision=batch.status,
            detail={"unresolved_issues": open_issues, "unassigned_images": unassigned_images},
            actor_scope=OWNER_SCOPE,
        ))
        db.commit()

    return _cleanup_terminal_batch(db, batch)


def _cleanup_terminal_batch(db: Session, batch: QuestionImportBatch) -> dict[str, Any]:
    cleanup_pending = False
    if batch.files_purged_at is None:
        folder = get_settings().question_import_dir.resolve() / str(batch.id)
        root = get_settings().question_import_dir.resolve()
        if folder.is_symlink() or folder.resolve().parent != root:
            cleanup_pending = True
        else:
            try:
                _purge_files(db, batch, now=datetime.now(timezone.utc))
                db.commit()
                cleanup_pending = folder.exists()
            except OSError:
                db.rollback()
                cleanup_pending = True
    return {"batch_id": str(batch.id), "status": batch.status, "stage": batch.stage,
            "files_purged_at": batch.files_purged_at.isoformat() if batch.files_purged_at else None,
            "cleanup_pending": cleanup_pending}


def end_partial_import_batch(db: Session, batch_id: uuid.UUID) -> dict[str, Any]:
    """Stop a partially committed batch while keeping formal question provenance."""
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.status == "ended_partial":
        return _cleanup_terminal_batch(db, batch)
    if batch.status not in {"review_pending", "failed", "cancelled"}:
        raise ImportProblem("COMMIT_CONFLICT", "当前批次不能结束为部分入库", 409)
    if not _has_formal_question(db, batch_id):
        raise ImportProblem("COMMIT_CONFLICT", "尚无正式入库题目，请使用取消任务", 409)
    items = list(db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id,
    )))
    remaining = sum(not item.is_fake and not (item.payload or {}).get("teacher_deleted_at")
                    and not (item.payload or {}).get("imported_question_id") for item in items)
    if not remaining:
        if batch.status != "cancelled":
            raise ImportProblem("COMMIT_CONFLICT", "候选题已全部处理，请完成批次", 409)
        issues = list_review_issues(db, batch_id)
        open_issues = sum(row["kind"] != "fragment" and not (row.get("handling") or {}).get("valid")
                          for row in issues)
        linked_assets = {str(asset_id) for item in items if not (item.payload or {}).get("teacher_deleted_at")
                         for asset_id in (((item.payload or {}).get("content") or {}).get("asset_ids") or [])}
        image_assets = ((((batch.checkpoint or {}).get("s3") or {}).get("images") or {}).get("assets") or [])
        unassigned_images = sum(str(asset.get("asset_id")) not in linked_assets
                                and not asset.get("duplicate_of_kept_image") for asset in image_assets)
        batch.status = "completed_with_unassigned" if open_issues or unassigned_images else "completed"
        batch.stage = "s6_completed"
        db.add(QuestionImportAuditEvent(
            batch_id=batch_id, item_id=None, kind="complete", decision=batch.status,
            detail={"reconciled_from": "cancelled", "unresolved_issues": open_issues,
                    "unassigned_images": unassigned_images}, actor_scope=OWNER_SCOPE,
        ))
        db.commit()
        return _cleanup_terminal_batch(db, batch)
    checkpoint = dict(batch.checkpoint or {})
    s3 = dict(checkpoint.get("s3") or {})
    for name in ("global_dedupe", "separate_answers", "answer_model_matching",
                 "answer_generation", "labels"):
        task = s3.get(name)
        if isinstance(task, dict) and task.get("status") in {
            "queued", "processing", "running", "auto_claimed",
        }:
            s3[name] = {**task, "status": "cancelled"}
            s3[name].pop("worker_token", None)
            s3[name].pop("lease_until", None)
    if s3:
        checkpoint["s3"] = s3
        batch.checkpoint = checkpoint
    batch.status = "ended_partial"
    batch.stage = "s6_ended_partial"
    batch.worker_token = None
    batch.lease_until = None
    db.add(QuestionImportAuditEvent(
        batch_id=batch_id, item_id=None, kind="complete", decision="ended_partial",
        detail={"remaining_candidates": remaining}, actor_scope=OWNER_SCOPE,
    ))
    db.commit()
    return _cleanup_terminal_batch(db, batch)
