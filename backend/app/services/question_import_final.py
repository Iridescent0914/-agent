"""One final teacher action saves review decisions and the formal import atomically."""
import hashlib
import json
import uuid

from sqlalchemy import select, text

from app.models import QuestionImportItem, QuestionImportCommit, QuestionImportAuditEvent
from app.schemas.question_import_s5 import S5ItemDecisionRequest, S5IssueDecisionRequest, S5AnswerSourceRequest, S5AnswerClaimRequest
from app.schemas.question_import_s6 import S6CommitRequest
from app.services.question_import import (
    ImportProblem, active_candidate, require_unexpired_import_batch, update_candidate,
)
from app.services.question_import_automation import _locked
from app.services.question_import_answer_structure import answer_structure
from app.services.question_import_s3_labels import _allowed_exam_points
from app.services.question_import_s3_review import list_review_issues
from app.services.question_import_s4_review import read_catalog_review, run_catalog_review, decide_catalog_match
from app.services.question_import_s5_review import decide_item, decide_issue, confirm_answer_source, claim_source_answer
from app.services.question_import_s3 import source_answer_identity
from app.services.question_import_s6_commit import commit_import, complete_import_batch, try_auto_complete_import_batch


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     default=str, separators=(",", ":")).encode()).hexdigest()


def _require_ready(batch):
    require_unexpired_import_batch(batch)
    if (batch.status != "review_pending" or
            ((batch.checkpoint or {}).get("automation") or {}).get("status") != "ready_for_confirmation"):
        raise ImportProblem("AUTOMATION_NOT_READY", "请等待自动流程完成后统一确认", 409)
    s3 = (batch.checkpoint or {}).get("s3") or {}
    if any((s3.get(key) or {}).get("status") in {"queued", "processing", "running", "auto_claimed"}
           for key in ("global_dedupe", "separate_answers", "answer_model_matching", "answer_generation", "labels")):
        raise ImportProblem("AUTOMATION_NOT_READY", "仍有模型任务正在处理，请完成后刷新统一工作台", 409)


def final_review(db, batch_id, *, refresh=False):
    batch = _locked(db, batch_id)
    _require_ready(batch)
    catalog = run_catalog_review(db, batch_id) if refresh else read_catalog_review(db, batch_id)
    items = [item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id).order_by(QuestionImportItem.ordinal))
        if active_candidate(item) and not item.is_fake and not item.payload.get("teacher_deleted_at")]
    points = _allowed_exam_points(db)
    issues = list_review_issues(db, batch_id)
    snapshot = _digest({"items": [(str(item.id), item.revision, item.payload) for item in items],
                        "catalog": catalog, "points": points, "issues": issues})
    return {"batch_id": str(batch_id), "snapshot": snapshot, "catalog": catalog,
            "issues": issues, "items": [
                {"id": str(item.id), "ordinal": item.ordinal, "revision": item.revision,
                 "payload": item.payload, "answer_structure": answer_structure(item.payload)} for item in items]}


def confirm_final_import(db, batch_id, request, *, actor):
    try:
        return _confirm_final_import(db, batch_id, request, actor=actor)
    except Exception:
        db.rollback()
        raise


def _confirm_final_import(db, batch_id, request, *, actor):
    batch = _locked(db, batch_id)
    signature_input = request.model_dump(mode="json")
    for row in signature_input["items"]:
        for key in ("selected_answer_id", "source_answer_issue_key"):
            if row[key] is None:
                row.pop(key)  # Preserve replay signatures from the questions-only release.
    signature = _digest(signature_input)
    prior = db.scalar(select(QuestionImportCommit).where(
        QuestionImportCommit.batch_id == batch_id,
        QuestionImportCommit.operation_id == request.operation_id,
    ))
    if prior is not None:
        if prior.request_signature != signature:
            raise ImportProblem("OPERATION_CONFLICT", "同一操作编号对应不同的最终确认内容", 409)
        if batch.status == "review_pending":
            try:
                complete_import_batch(db, batch_id)
            except ImportProblem:
                db.rollback()
        return {**prior.result, "replayed": True, "batch_status": batch.status,
                "skipped": sum(row.route == "skip" for row in request.items)}
    _require_ready(batch)
    db.execute(text("LOCK TABLE questions IN SHARE ROW EXCLUSIVE MODE"))
    view = final_review(db, batch_id)
    if view["snapshot"] != request.snapshot:
        raise ImportProblem("FINAL_REVIEW_CHANGED", "候选题、考点或查重依据已变化，请刷新统一确认工作台", 409)
    ids = {row.item_id for row in request.items}
    if not ids and any(row["payload"].get("teacher_decision", "pending") not in
                       {"rejected", "skipped_duplicate"} for row in view["items"]):
        raise ImportProblem("FINAL_SELECTION_REQUIRED", "还有待处理候选题，请选择要入库或跳过的题目", 409)
    items = {item.id: item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id, QuestionImportItem.id.in_(ids),
    ).order_by(QuestionImportItem.id).with_for_update())}
    before = {row["item_id"]: row for row in view["catalog"]["items"]}
    source_issues = {row["key"]: row for row in view["issues"] if row["kind"] == "answer"}
    # Validate the whole displayed set before a source claim changes any candidate version.
    for selection in request.items:
        item = items.get(selection.item_id)
        if item is None or item.revision != selection.expected_revision:
            raise ImportProblem("REVISION_CONFLICT", "候选题版本已变化，请刷新统一确认工作台", 409)
        if item.payload.get("teacher_decision") == "skipped_duplicate":
            raise ImportProblem("EXACT_DUPLICATE", "此题已按题库已有题跳过，请取消选择", 409)
    for selection in request.items:
        item = items[selection.item_id]
        if selection.source_answer_issue_key:
            original_issue = source_issues.get(selection.source_answer_issue_key)
            if original_issue is None:
                raise ImportProblem("FINAL_REVIEW_CHANGED", "待认领资料答案已变化，请刷新工作台", 409)
            identity = source_answer_identity(original_issue["source_answer"])
            current_issue = next((row for row in list_review_issues(db, batch_id)
                                  if row["kind"] == "answer" and source_answer_identity(row["source_answer"]) == identity), None)
            if current_issue is None:
                raise ImportProblem("ANSWER_ALREADY_LINKED", "此资料答案已经关联，请刷新工作台", 409)
            claim_source_answer(db, batch_id, S5AnswerClaimRequest(
                issue_key=current_issue["key"], signature=current_issue["signature"],
                item_id=item.id, expected_revision=item.revision))
        changes = {}
        if selection.selected_answer_id and selection.selected_answer_id != item.payload.get("selected_answer_id"):
            changes["selected_answer_id"] = selection.selected_answer_id
        if selection.question_text is not None and selection.question_text != item.payload["content"]["question_text"]:
            changes["content"] = {**item.payload["content"], "question_text": selection.question_text}
        tags = item.payload.get("tags") or {}
        tag_changes = {}
        for key in ("exam_point_id", "question_type", "difficulty"):
            value = getattr(selection, key)
            if value is not None and str(value) != str(tags.get(key)):
                tag_changes[key] = str(value) if key == "exam_point_id" else value
        if tag_changes:
            changes["tags"] = tag_changes
        selected_answer = next((answer for answer in item.payload.get("answers") or []
                                if answer.get("answer_id") == (selection.selected_answer_id or item.payload.get("selected_answer_id"))), {})
        if selection.answer_text is not None and selection.answer_text != selected_answer.get("text", ""):
            if not selection.answer_text.strip():
                raise ImportProblem("ANSWER_MISSING", "修改答案时请填写内容，或保留原答案并仅题目入库", 409)
            changes["teacher_answer_text"] = selection.answer_text
        if changes:
            update_candidate(db, batch_id, item.id, expected_revision=item.revision, changes=changes)
    # Check fresh catalog content under the write lock; translate decisions by question identity.
    refreshed = {row["item_id"]: row for row in run_catalog_review(db, batch_id)["items"]}
    for selection in request.items:
        item = items[selection.item_id]
        old_matches = {row["id"]: row for row in before.get(str(item.id), {}).get("matches", [])}
        decisions = {}
        for decision in selection.matches:
            old = old_matches.get(str(decision.match_id))
            if old is None:
                raise ImportProblem("FINAL_REVIEW_CHANGED", "相似题记录已变化，请刷新工作台", 409)
            decisions[old["question_id"]] = decision
        current = refreshed.get(str(item.id)) or {}
        for match in current.get("matches") or []:
            if match["kind"] == "exact":
                raise ImportProblem("EXACT_DUPLICATE", "正式题库已存在相同题，请刷新工作台并取消选择", 409)
            decision = decisions.get(match["question_id"])
            if decision is None and match["decision"] not in {"not_duplicate", "keep_variant", "unrelated"}:
                raise ImportProblem("FINAL_REVIEW_REQUIRED", "请在统一工作台判断本题全部相似题", 409)
            if decision is not None:
                if decision.decision == "skip_existing" and selection.route != "skip":
                    raise ImportProblem("FINAL_REVIEW_REQUIRED", "判断为已有题时请选择跳过本题", 409)
                decide_catalog_match(db, batch_id, item.id, uuid.UUID(match["id"]),
                                     expected_revision=item.revision, decision=decision.decision,
                                     reason=decision.reason)
    selections = []
    skipped = 0
    for selection in request.items:
        item = items[selection.item_id]
        if selection.route == "skip":
            if item.payload.get("teacher_decision") != "skipped_duplicate":
                decide_item(db, batch_id, item.id, S5ItemDecisionRequest(
                    expected_revision=item.revision, decision="rejected", reason="最终统一确认：跳过本题"))
            skipped += 1
            continue
        if selection.route == "direct_pool" and item.payload.get("answer_match_status") in {"uncertain", "unmatched", "conflict"}:
            confirm_answer_source(db, batch_id, item.id, S5AnswerSourceRequest(
                expected_revision=item.revision, selected_answer_id=item.payload.get("selected_answer_id") or "",
                reason="最终统一确认：教师核对答案与题目对应"))
        for issue in list_review_issues(db, batch_id):
            if issue["key"] in selection.acknowledged_issue_keys and str(item.id) in issue["candidate_item_ids"]:
                if issue["kind"] != "fragment":
                    decide_issue(db, batch_id, S5IssueDecisionRequest(
                        issue_key=issue["key"], signature=issue["signature"], decision="acknowledged",
                        reason="最终统一确认：教师已核对"))
        approved = decide_item(db, batch_id, item.id, S5ItemDecisionRequest(
            expected_revision=item.revision, decision="approved", route=selection.route,
            answer_review_items=selection.answer_review_items))
        selections.append({"item_id": item.id, "expected_revision": item.revision,
                           "question_event_id": approved["question_event_id"]})
    remaining = any(active_candidate(item) and item.payload.get("teacher_decision", "pending") not in {"rejected", "skipped_duplicate"}
                    for item in db.scalars(select(QuestionImportItem).where(QuestionImportItem.batch_id == batch_id))
                    if item.id not in ids and not item.is_fake)
    state = {**batch.checkpoint["automation"], "status": "ready_for_confirmation" if remaining else "completed"}
    batch.checkpoint = {**batch.checkpoint, "automation": state}
    db.add(QuestionImportAuditEvent(batch_id=batch_id, kind="automation_final", decision="confirmed",
                                   signature=signature, actor_scope=actor,
                                   detail={"operation_id": str(request.operation_id), "skipped": skipped}))
    if selections:
        result = commit_import(db, batch_id, S6CommitRequest(operation_id=request.operation_id, items=selections),
                               operation_signature=signature)
    else:
        result = {"batch_id": str(batch_id), "operation_id": str(request.operation_id),
                  "count": 0, "items": [], "skipped": skipped, "replayed": False}
        db.add(QuestionImportCommit(batch_id=batch_id, operation_id=request.operation_id,
                                    request_signature=signature, result=result))
        db.commit()
    if not remaining and batch.status == "review_pending":
        try:
            completion = complete_import_batch(db, batch_id)
            result = {**result, "batch_status": completion["status"]}
        except ImportProblem:
            db.rollback()
            result = {**result, **try_auto_complete_import_batch(db, batch_id)}
    return {**result, "skipped": skipped, "batch_status": batch.status}
