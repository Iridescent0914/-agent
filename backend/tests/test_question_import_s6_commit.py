from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import get_db
from app.main import app
from app.models import ExamPoint, KnowledgePoint, Question, QuestionImportAuditEvent, QuestionImportBatch, QuestionImportCommit
from app.services.exam_point_catalog import catalog_points, chapter_key
from app.schemas.question_import_s5 import S5IssueDecisionRequest, S5ItemDecisionRequest
from app.schemas.question_import_s6 import S6CommitRequest
from app.services.question_import import ImportProblem, cancel_batch, delete_terminal_batch
from app.services.question_import_s4_review import _candidate_signature
from app.services.question_import_s3_images import list_images
from app.services.question_import_s3_review import list_review_issues
from app.services.question_import_s5_review import decide_issue, decide_item
from app.services.question_import_s6_commit import (
    commit_import, complete_import_batch, end_partial_import_batch, reconcile_ready_import_batches,
)
from app.services.question_policy import automatic_pool_ready
from tests.test_question_import_s5_preflight import _case, _second_item, db  # noqa: F401


def _approve(db, batch, item, *, route="library_only", review_items=None):
    return decide_item(db, batch.id, item.id, S5ItemDecisionRequest(
        expected_revision=item.revision, decision="approved", route=route,
        answer_review_items=review_items,
    ))


def _request(items, operation_id=None):
    return S6CommitRequest(operation_id=operation_id or uuid.uuid4(), items=[
        {"item_id": item.id, "expected_revision": item.revision,
         "question_event_id": uuid.UUID(approval["question_event_id"])}
        for item, approval in items
    ])


def _attach_image(db, batch, item, check, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "teacher_asset_dir", tmp_path / "teacher")
    asset_id = uuid.uuid4()
    buffer = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buffer, format="PNG")
    source = settings.question_import_dir / str(batch.id) / f"s3-image-{asset_id.hex}.png"
    source.parent.mkdir(parents=True)
    source.write_bytes(buffer.getvalue())
    batch.checkpoint = {"s3": {"global_dedupe": {"status": "completed"},
                               "images": {"assets": [{"asset_id": str(asset_id),
                                                       "source_file_id": None}]}}}
    item.payload = {**item.payload, "content": {**item.payload["content"],
                    "asset_ids": [str(asset_id)]}}
    db.flush()
    check.candidate_signature = _candidate_signature(db, batch.id, item)
    db.flush()
    return buffer.getvalue()


def test_incomplete_s2_fragment_is_read_only_advice_and_does_not_block_completion(db):
    batch, item, _ = _case(db)
    batch.checkpoint = {**batch.checkpoint, "s2": {"units": [{
        "incomplete_review_required": True,
        "unresolved_fragments": [{"page": 1, "text": "第 2 题题干不清楚",
                                  "reason": "无法完整转录"}],
    }]}}
    db.flush()
    issue = next(row for row in list_review_issues(db, batch.id) if row["kind"] == "fragment")
    with pytest.raises(ImportProblem) as error:
        decide_issue(db, batch.id, S5IssueDecisionRequest(
            issue_key=issue["key"], signature=issue["signature"],
            decision="acknowledged", reason="无需额外确认"))
    assert error.value.code == "S2_FRAGMENT_ADVISORY"
    approval = _approve(db, batch, item)
    request = _request([(item, approval)])
    result = commit_import(db, batch.id, request)
    assert result["count"] == 1
    db.refresh(batch)
    assert batch.status == "completed"
    assert db.scalar(select(Question).where(Question.import_batch_id == batch.id)) is not None


def test_library_commit_creates_formal_question_and_replays_once(db):
    batch, item, _ = _case(db)
    approval = _approve(db, batch, item)
    request = _request([(item, approval)])
    first = commit_import(db, batch.id, request)
    question = db.get(Question, uuid.UUID(first["items"][0]["question_id"]))
    assert question.import_item_id == item.id
    assert question.source_review_status == "reviewed"
    assert question.grading_readiness == "raw_answer_only"
    assert not automatic_pool_ready(question)
    assert question.correct_answer is None
    assert item.payload["imported_question_id"] == str(question.id)
    assert first["count"] == 1 and first["replayed"] is False
    assert first["batch_status"] == batch.status == "completed"
    assert batch.files_purged_at is not None

    replay = commit_import(db, batch.id, request)
    assert replay["items"] == first["items"] and replay["replayed"] is True
    assert db.scalar(select(QuestionImportCommit).where(
        QuestionImportCommit.batch_id == batch.id)).result == {
            key: value for key, value in first.items() if key not in {"batch_status", "cleanup_pending"}
        }

    conflict = _request([(item, approval)], operation_id=request.operation_id)
    conflict.items[0].expected_revision += 1
    with pytest.raises(ImportProblem) as error:
        commit_import(db, batch.id, conflict)
    assert error.value.code == "OPERATION_CONFLICT"


@pytest.mark.parametrize("status", ["completed", "ended_partial"])
def test_delete_finished_batch_preserves_formal_question(db, status):
    batch, item, _ = _case(db)
    approval = _approve(db, batch, item)
    result = commit_import(db, batch.id, _request([(item, approval)]))
    question_id = uuid.UUID(result["items"][0]["question_id"])
    source_file = db.get(Question, question_id).source_file
    batch.status = status
    db.commit()

    delete_terminal_batch(db, batch.id)
    db.commit()
    db.expire_all()

    question = db.get(Question, question_id)
    assert question is not None
    assert question.source_file == source_file
    assert question.import_batch_id is None
    assert question.import_item_id is None
    assert db.get(QuestionImportBatch, batch.id) is None


def test_uncoded_catalog_exam_point_creates_knowledge_point_on_commit(db):
    batch, item, check = _case(db)
    key, chapter, point = next(row for row in catalog_points() if row[1]["code"] is None)
    exam = db.scalar(select(ExamPoint).where(ExamPoint.knowledge_point_key == key, ExamPoint.is_default))
    assert exam is not None
    assert db.scalar(select(KnowledgePoint.id).where(KnowledgePoint.code == key)) is None
    item.payload = {**item.payload, "tags": {
        **item.payload["tags"], "exam_point_id": str(exam.id), "main_kp_code": key,
        "grade": chapter["grade"], "chapter_code": chapter_key(chapter),
        "section": point["section"], "core_literacies": point["core_competencies"],
    }}
    db.flush()
    check.candidate_signature = _candidate_signature(db, batch.id, item)
    db.flush()
    approval = _approve(db, batch, item)
    result = commit_import(db, batch.id, _request([(item, approval)]))
    question = db.get(Question, uuid.UUID(result["items"][0]["question_id"]))
    assert question.exam_point_id == exam.id
    assert question.main_knowledge_point.code == key
    assert question.chapter_code == chapter_key(chapter)
    assert question.grade == chapter["grade"]


def test_source_question_number_uses_batch_ordinal_when_original_numbers_repeat(db):
    batch, first, _ = _case(db)
    second = _second_item(db, batch, first)
    for item in (first, second):
        item.payload = {**item.payload, "source": {"original_number": "第 1 题"}}
    db.flush()

    approvals = [(item, _approve(db, batch, item)) for item in (first, second)]
    result = commit_import(db, batch.id, _request(approvals))
    assert result["count"] == 2
    formal = list(db.scalars(select(Question).where(Question.import_batch_id == batch.id)))
    assert {question.import_item_id: question.source_question_number for question in formal} == {
        first.id: 1, second.id: 2,
    }
    assert first.payload["source"]["original_number"] == "第 1 题"
    assert second.payload["source"]["original_number"] == "第 1 题"

    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        details = [client.get(f"/api/v1/questions/{question.id}") for question in formal]
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert all(response.status_code == 200 for response in details)
    assert {response.json()["source_question_number"] for response in details} == {1, 2}
    assert all(response.json()["source_number_kind"] == "batch_ordinal" for response in details)
    assert all(response.json()["source_original_number"] == "第 1 题" for response in details)


def test_old_import_number_is_not_labeled_as_batch_ordinal(db):
    batch, item, _ = _case(db)
    item.payload = {**item.payload, "source": {"original_number": "第 17 题"}}
    db.flush()
    approval = _approve(db, batch, item)
    result = commit_import(db, batch.id, _request([(item, approval)]))
    question = db.get(Question, uuid.UUID(result["items"][0]["question_id"]))
    question.source_question_number = 17  # Simulate a formal question written by the old import rule.
    db.flush()

    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).get(f"/api/v1/questions/{question.id}")
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200
    assert response.json()["source_number_kind"] == "legacy_import_number"
    assert response.json()["source_original_number"] == "第 17 题"


def test_direct_pool_commit_promotes_s5_approved_answer(db):
    batch, item, check = _case(db)
    item.payload = {**item.payload, "selected_answer_id": "a1", "answer_match_status": "matched",
                    "answers": [{"answer_id": "a1", "answer_source": "source_extracted",
                                 "text": "A", "teacher_confirmed": False}]}
    check.candidate_signature = _candidate_signature(db, batch.id, item)
    db.flush()
    approval = _approve(db, batch, item, route="direct_pool", review_items=[
        {"item_id": "answer-1", "answer": "A", "answer_match_type": "choice"},
    ])
    result = commit_import(db, batch.id, _request([(item, approval)]))
    question = db.get(Question, uuid.UUID(result["items"][0]["question_id"]))
    assert question.source_review_status == "reviewed"
    assert question.grading_readiness == "machine_ready"
    assert automatic_pool_ready(question)
    assert question.correct_answer["items"][0]["answer"] == "A"
    assert question.review_revision == 2
    assert [row["type"] for row in question.review_history] == ["s6_import", "promoted"]


def test_one_blocked_selection_prevents_every_question_write(db):
    batch, first, _ = _case(db)
    second = _second_item(db, batch, first)
    approval = _approve(db, batch, first)
    request = _request([(first, approval), (second, approval)])
    with pytest.raises(ImportProblem) as error:
        commit_import(db, batch.id, request)
    assert error.value.code == "S6_COMMIT_BLOCKED"
    assert not db.scalar(select(Question).where(Question.import_batch_id == batch.id))
    assert not db.scalar(select(QuestionImportCommit).where(QuestionImportCommit.batch_id == batch.id))


def test_expiry_during_commit_rolls_back_formal_question(db, monkeypatch):
    batch, item, _ = _case(db)
    approval = _approve(db, batch, item)
    request = _request([(item, approval)])
    db.commit()

    def expire_before_write(_db, _batch_id, _item, _created):
        batch.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        return []

    monkeypatch.setattr("app.services.question_import_s6_commit._copy_assets", expire_before_write)
    with pytest.raises(ImportProblem) as error:
        commit_import(db, batch.id, request)
    assert error.value.code == "FILE_EXPIRED"
    assert not db.scalar(select(Question).where(Question.import_item_id == item.id))
    assert not db.scalar(select(QuestionImportCommit).where(
        QuestionImportCommit.batch_id == batch.id))


def test_formal_image_is_copied_out_of_temporary_import_dir(db, tmp_path, monkeypatch):
    batch, item, check = _case(db)
    image = _attach_image(db, batch, item, check, tmp_path, monkeypatch)
    approval = _approve(db, batch, item)
    result = commit_import(db, batch.id, _request([(item, approval)]))
    question = db.get(Question, uuid.UUID(result["items"][0]["question_id"]))
    target = get_settings().teacher_asset_dir / question.assets[0]["path"].split("/")[-1]
    assert question.has_image is True
    assert target.read_bytes() == image
    complete_import_batch(db, batch.id)
    assert target.read_bytes() == image
    assert not (get_settings().question_import_dir / str(batch.id)).exists()


def test_last_commit_auto_deletes_only_unmatched_temporary_images(db, tmp_path, monkeypatch):
    batch, first, check = _case(db)
    second = _second_item(db, batch, first)
    _attach_image(db, batch, first, check, tmp_path, monkeypatch)
    linked_id = first.payload["content"]["asset_ids"][0]
    orphan_id = uuid.uuid4()
    orphan = get_settings().question_import_dir / str(batch.id) / f"s3-image-{orphan_id.hex}.png"
    orphan.write_bytes(b"unmatched temporary image")
    checkpoint = dict(batch.checkpoint)
    s3 = dict(checkpoint["s3"])
    images = dict(s3["images"])
    images["assets"] = [*images["assets"], {"asset_id": str(orphan_id)}]
    s3["images"] = images
    checkpoint["s3"] = s3
    batch.checkpoint = checkpoint
    db.flush()

    first_approval = _approve(db, batch, first)
    commit_import(db, batch.id, _request([(first, first_approval)]))
    assert orphan.exists()
    assert len(list_images(db, batch.id)["assets"]) == 2

    second_approval = _approve(db, batch, second)
    commit_import(db, batch.id, _request([(second, second_approval)]))
    assert not orphan.exists()
    linked = get_settings().question_import_dir / str(batch.id) / f"s3-image-{uuid.UUID(linked_id).hex}.png"
    assert not linked.exists()
    assert batch.status == "completed"
    assert (get_settings().teacher_asset_dir / f"{uuid.uuid5(batch.id, linked_id).hex}.png").exists()
    cleanup = db.scalar(select(QuestionImportAuditEvent).where(
        QuestionImportAuditEvent.batch_id == batch.id,
        QuestionImportAuditEvent.kind == "image_cleanup"))
    assert cleanup.detail["asset_ids"] == [str(orphan_id)]


def test_failed_pool_promotion_rolls_back_question_and_removes_new_asset(db, tmp_path, monkeypatch):
    batch, item, check = _case(db)
    _attach_image(db, batch, item, check, tmp_path, monkeypatch)
    item.payload = {**item.payload, "selected_answer_id": "a1", "answer_match_status": "matched",
                    "answers": [{"answer_id": "a1", "answer_source": "source_extracted",
                                 "text": "A", "teacher_confirmed": False}]}
    check.candidate_signature = _candidate_signature(db, batch.id, item)
    db.flush()
    approval = _approve(db, batch, item, route="direct_pool", review_items=[
        {"item_id": "answer-1", "answer": "A", "answer_match_type": "choice"},
    ])
    asset_id = uuid.UUID(item.payload["content"]["asset_ids"][0])
    target = get_settings().teacher_asset_dir / f"{uuid.uuid5(batch.id, str(asset_id)).hex}.png"

    def fail_promotion(*args, **kwargs):
        raise RuntimeError("simulated promotion failure")

    monkeypatch.setattr("app.services.question_import_s6_commit.promote_question", fail_promotion)
    with pytest.raises(RuntimeError, match="simulated promotion failure"):
        commit_import(db, batch.id, _request([(item, approval)]))
    assert not target.exists()
    assert not db.scalar(select(Question).where(
        Question.original_qid == f"bulk.{batch.id.hex}.{item.id.hex}"))


def test_commit_http_contract_and_idempotent_retry(db):
    batch, item, _ = _case(db)
    approval = _approve(db, batch, item)
    request = _request([(item, approval)])
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        url = f"/api/v1/question-imports/{batch.id}/s6/commit"
        first = client.post(url, json=request.model_dump(mode="json"))
        second = client.post(url, json=request.model_dump(mode="json"))
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert first.status_code == second.status_code == 200
    assert first.json()["count"] == 1
    assert second.json()["replayed"] is True
    assert second.json()["items"] == first.json()["items"]


def test_complete_requires_all_candidates_resolved_and_is_repeatable(db):
    batch, item, _ = _case(db)
    with pytest.raises(ImportProblem) as error:
        complete_import_batch(db, batch.id)
    assert error.value.code == "S6_BATCH_INCOMPLETE"
    approval = _approve(db, batch, item)
    with pytest.raises(ImportProblem) as uncommitted:
        complete_import_batch(db, batch.id)
    assert uncommitted.value.code == "S6_BATCH_INCOMPLETE"
    request = _request([(item, approval)])
    commit_import(db, batch.id, request)
    assert batch.status == "completed"
    completed = complete_import_batch(db, batch.id)
    assert completed["status"] == "completed"
    assert completed["stage"] == "s6_completed"
    assert completed["cleanup_pending"] is False
    assert complete_import_batch(db, batch.id)["status"] == "completed"
    assert commit_import(db, batch.id, request)["replayed"] is True


def test_complete_purges_temporary_source_after_formal_commit(db, tmp_path, monkeypatch):
    batch, item, _ = _case(db)
    monkeypatch.setattr(get_settings(), "question_import_dir", tmp_path / "imports")
    source_id = uuid.uuid4()
    batch.files = [{"file_id": str(source_id), "original_name": "questions.pdf", "role": "questions"}]
    source = get_settings().question_import_dir / str(batch.id) / source_id.hex
    source.parent.mkdir(parents=True)
    source.write_bytes(b"temporary source")
    approval = _approve(db, batch, item)
    result = commit_import(db, batch.id, _request([(item, approval)]))
    question_id = uuid.UUID(result["items"][0]["question_id"])
    assert batch.status == "completed"
    assert not source.exists()
    closed = complete_import_batch(db, batch.id)
    assert closed["files_purged_at"] is not None
    assert not source.exists()
    assert db.get(Question, question_id) is not None


@pytest.mark.parametrize("status", ["completed", "completed_with_unassigned"])
def test_completed_batch_cannot_be_cancelled_even_with_old_stage(db, status):
    batch, _, _ = _case(db)
    batch.status = status
    batch.stage = "cancelled"
    db.flush()

    with pytest.raises(ImportProblem) as error:
        cancel_batch(db, batch.id)

    assert error.value.code == "COMMIT_CONFLICT"
    assert batch.status == status
    assert batch.stage == "cancelled"


def test_partial_end_keeps_formal_question_and_cleans_files(db, tmp_path, monkeypatch):
    batch, first, _ = _case(db)
    _second_item(db, batch, first)
    monkeypatch.setattr(get_settings(), "question_import_dir", tmp_path / "imports")
    source_id = uuid.uuid4()
    batch.files = [{"file_id": str(source_id), "original_name": "questions.pdf", "role": "questions"}]
    source = get_settings().question_import_dir / str(batch.id) / source_id.hex
    source.parent.mkdir(parents=True)
    source.write_bytes(b"temporary source")
    approval = _approve(db, batch, first)
    result = commit_import(db, batch.id, _request([(first, approval)]))
    assert result["batch_status"] == "review_pending"
    assert source.exists()

    with pytest.raises(ImportProblem) as error:
        cancel_batch(db, batch.id)
    assert error.value.code == "COMMIT_CONFLICT"
    ended = end_partial_import_batch(db, batch.id)
    assert ended["status"] == "ended_partial"
    assert ended["cleanup_pending"] is False
    assert not source.exists()
    assert db.get(Question, uuid.UUID(result["items"][0]["question_id"])) is not None
    assert end_partial_import_batch(db, batch.id)["status"] == "ended_partial"


def test_last_rejected_candidate_completes_after_prior_formal_commit(db):
    batch, first, _ = _case(db)
    second = _second_item(db, batch, first)
    approval = _approve(db, batch, first)
    result = commit_import(db, batch.id, _request([(first, approval)]))
    assert result["batch_status"] == "review_pending"
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).post(
            f"/api/v1/question-imports/{batch.id}/s5/items/{second.id}/decision",
            json={"expected_revision": second.revision, "decision": "rejected",
                  "reason": "题目不适合本批次"},
        )
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200
    assert batch.status == "completed"
    assert batch.files_purged_at is not None


def test_previously_cancelled_partial_batch_can_be_ended(db):
    batch, first, _ = _case(db)
    _second_item(db, batch, first)
    approval = _approve(db, batch, first)
    commit_import(db, batch.id, _request([(first, approval)]))
    batch.status = "cancelled"
    batch.stage = "cancelled"
    db.commit()
    result = end_partial_import_batch(db, batch.id)
    assert result["status"] == "ended_partial"
    assert result["files_purged_at"] is not None


def test_previously_cancelled_fully_imported_batch_can_be_completed(db):
    batch, item, _ = _case(db)
    approval = _approve(db, batch, item)
    commit_import(db, batch.id, _request([(item, approval)]))
    batch.status = "cancelled"
    batch.stage = "cancelled"
    batch.files_purged_at = None
    db.commit()
    result = end_partial_import_batch(db, batch.id)
    assert result["status"] == "completed"
    assert result["files_purged_at"] is not None


def test_maintenance_finishes_previously_committed_ready_batch(db):
    batch, item, _ = _case(db)
    approval = _approve(db, batch, item)
    commit_import(db, batch.id, _request([(item, approval)]))
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.files_purged_at = None
    db.commit()
    assert reconcile_ready_import_batches(db) >= 1
    assert batch.status == "completed"
    assert batch.files_purged_at is not None


def test_batch_page_filters_partially_ended_tasks(db):
    batch, _, _ = _case(db)
    batch.status = "ended_partial"
    batch.stage = "s6_ended_partial"
    db.flush()
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        response = client.get("/api/v1/question-imports/page",
                              params={"status_filter": "ended_partial", "page": 1, "page_size": 10})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200
    assert any(row["id"] == str(batch.id) for row in response.json()["items"])
    assert response.json()["total"] >= 1


def test_batch_page_counts_formal_question_linked_through_item(db):
    batch, item, _ = _case(db)
    approval = _approve(db, batch, item)
    result = commit_import(db, batch.id, _request([(item, approval)]))
    question = db.get(Question, uuid.UUID(result["items"][0]["question_id"]))
    question.import_batch_id = None
    batch.status = "cancelled"
    batch.stage = "cancelled"
    db.commit()
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).get("/api/v1/question-imports/page",
                                       params={"status_filter": "cancelled"})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200
    assert response.json()["imported_counts"][str(batch.id)] == 1


def test_batch_history_can_page_past_first_hundred(db):
    batch, _, _ = _case(db)
    db.add_all(QuestionImportBatch(
        id=uuid.uuid4(), owner_scope=batch.owner_scope, request_fingerprint=uuid.uuid4().hex,
        catalog_snapshot_sha256=batch.catalog_snapshot_sha256, source_mode=batch.source_mode,
        status="completed", stage="s6_completed", files=[], checkpoint={},
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        files_purged_at=datetime.now(timezone.utc),
    ) for _ in range(100))
    db.flush()
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).get("/api/v1/question-imports/page",
                                       params={"status_filter": "all", "page": 11, "page_size": 10})
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200
    assert response.json()["total"] >= 101
    assert response.json()["items"]


def test_complete_http_reports_unfinished_candidates(db):
    batch, _, _ = _case(db)
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).post(f"/api/v1/question-imports/{batch.id}/s6/complete")
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 409
    assert response.json()["code"] == "S6_BATCH_INCOMPLETE"
    assert response.json()["details"][0]["ordinal"] == 1
