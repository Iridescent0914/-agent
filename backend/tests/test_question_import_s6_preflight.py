from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.database import get_db
from app.main import app
from app.models import Question
from app.schemas.question_import_s5 import S5ItemDecisionRequest
from app.schemas.question_import_s6 import S6CommitRequest, S6CommitSelection, S6PreflightRequest
from app.services.question_fingerprint_v2 import catalog_content_key, fingerprint
from app.services.question_import_s4_exact import _candidate_key
from app.services.question_import_s4_review import decide_catalog_match, run_catalog_review
from app.services.question_import_s5_review import decide_item, read_item_reviews
from app.services.question_import_s6_commit import commit_import, complete_import_batch
from app.services.question_import import ImportProblem
from app.services.question_import_s6_preflight import preflight_commit
from tests.test_question_import_s5_preflight import _case, _second_item, db


def _selection(item, event_id):
    return S6CommitSelection(item_id=item.id, expected_revision=item.revision,
                             question_event_id=uuid.UUID(event_id))


def _codes(row):
    return {problem["code"] for problem in row["blockers"]}


def test_requires_current_s5_approval_and_exact_event(db):
    batch, item, _ = _case(db)
    missing = preflight_commit(db, batch.id, S6PreflightRequest(items=[
        _selection(item, str(uuid.uuid4()))]))
    assert _codes(missing["items"][0]) == {"REVIEW_NOT_APPROVED"}

    saved = decide_item(db, batch.id, item.id, S5ItemDecisionRequest(
        expected_revision=item.revision, decision="approved", route="library_only"))
    request = S6PreflightRequest(items=[_selection(item, saved["question_event_id"])])
    ready = preflight_commit(db, batch.id, request)
    assert ready["summary"] == {"selected": 1, "eligible": 1, "blocked": 0,
                                "library_only": 1, "direct_pool": 0}
    assert ready["items"][0]["eligible"] is True

    stale_event = preflight_commit(db, batch.id, S6PreflightRequest(items=[
        _selection(item, str(uuid.uuid4()))]))
    assert "REVIEW_CHANGED" in _codes(stale_event["items"][0])
    assert "REVISION_CONFLICT" in _codes(preflight_commit(db, batch.id,
        S6PreflightRequest(items=[S6CommitSelection(
            item_id=item.id, expected_revision=item.revision - 1,
            question_event_id=uuid.UUID(saved["question_event_id"]))]))["items"][0])


def test_new_catalog_exact_match_blocks_after_s5_approval(db):
    batch, item, _ = _case(db)
    saved = decide_item(db, batch.id, item.id, S5ItemDecisionRequest(
        expected_revision=item.revision, decision="approved", route="library_only"))
    formal = db.scalar(select(Question).where(Question.has_image.is_(False),
                                              Question.archived_at.is_(None)))
    assert formal is not None
    formal.question_text = item.payload["content"]["question_text"]
    formal.options = item.payload["content"]["options"]
    formal.exact_fingerprint_v2 = None
    db.flush()
    unindexed = preflight_commit(db, batch.id, S6PreflightRequest(items=[
        _selection(item, saved["question_event_id"])]))
    assert "UNINDEXED_CATALOG" in {warning["code"] for warning in unindexed["items"][0]["warnings"]}
    formal.exact_fingerprint_v2 = fingerprint(_candidate_key(db, batch.id, item))
    db.flush()

    result = preflight_commit(db, batch.id, S6PreflightRequest(items=[
        _selection(item, saved["question_event_id"])]))
    assert "EXACT_DUPLICATE" in _codes(result["items"][0])
    assert result["summary"]["blocked"] == 1

    run_catalog_review(db, batch.id)
    assert item.payload["teacher_decision"] == "skipped_duplicate"
    assert not next(row for row in read_item_reviews(db, batch.id)["items"]
                    if row["item_id"] == str(item.id))["valid"]
    refreshed = preflight_commit(db, batch.id, S6PreflightRequest(items=[
        _selection(item, saved["question_event_id"])]))
    assert "EXACT_DUPLICATE" in _codes(refreshed["items"][0])


def test_expired_batch_without_images_cannot_commit_or_complete(db):
    batch, item, _ = _case(db)
    approval = decide_item(db, batch.id, item.id, S5ItemDecisionRequest(
        expected_revision=item.revision, decision="approved", route="library_only"))
    selection = _selection(item, approval["question_event_id"])
    batch.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.flush()

    result = preflight_commit(db, batch.id, S6PreflightRequest(items=[selection]))
    assert "FILE_EXPIRED" in _codes(result["items"][0])
    with pytest.raises(ImportProblem) as error:
        commit_import(db, batch.id, S6CommitRequest(
            operation_id=uuid.uuid4(), items=[selection]))
    assert error.value.code == "FILE_EXPIRED"
    assert not db.scalar(select(Question).where(Question.import_item_id == item.id))
    with pytest.raises(ImportProblem) as error:
        complete_import_batch(db, batch.id)
    assert error.value.code == "FILE_EXPIRED"
    assert complete_import_batch(db, batch.id, automatic=True) is None


@pytest.mark.parametrize("non_duplicate_decision", ["not_duplicate", "keep_variant", "unrelated"])
def test_new_near_match_blocks_commit_until_s4_decision_and_s5_reapproval(db, non_duplicate_decision):
    batch, item, _ = _case(db)
    approval = decide_item(db, batch.id, item.id, S5ItemDecisionRequest(
        expected_revision=item.revision, decision="approved", route="library_only"))
    selection = _selection(item, approval["question_event_id"])
    request = S6PreflightRequest(items=[selection])
    assert preflight_commit(db, batch.id, request)["summary"]["blocked"] == 0

    source = db.scalar(select(Question).where(Question.has_image.is_(False),
                                              Question.archived_at.is_(None)))
    assert source is not None
    values = {column.name: getattr(source, column.name) for column in Question.__table__.columns
              if column.name not in {"id", "original_qid", "created_at", "updated_at",
                                     "import_batch_id", "import_item_id"}}
    formal = Question(id=uuid.uuid4(), original_qid="s6-near-" + uuid.uuid4().hex, **values)
    formal.question_text = "计算以下算式的结果是多少？"
    formal.options = item.payload["content"]["options"]
    formal.assets = []
    formal.has_image = False
    formal.exact_fingerprint_v2 = fingerprint(catalog_content_key(
        formal.question_text, formal.options, formal.assets))
    db.add(formal)
    db.flush()

    blocked = preflight_commit(db, batch.id, request)
    assert "NEW_NEAR_MATCH_REVIEW_REQUIRED" in _codes(blocked["items"][0])
    assert "EXACT_DUPLICATE" not in _codes(blocked["items"][0])
    with pytest.raises(ImportProblem) as error:
        commit_import(db, batch.id, S6CommitRequest(
            operation_id=uuid.uuid4(), items=[selection]))
    assert error.value.code == "S6_COMMIT_BLOCKED"
    assert not db.scalar(select(Question).where(Question.import_item_id == item.id))

    catalog = run_catalog_review(db, batch.id)
    reviewed = next(row for row in catalog["items"][0]["matches"]
                    if row["question_id"] == str(formal.id))
    assert reviewed["decision"] == "pending"
    decide_catalog_match(db, batch.id, item.id, uuid.UUID(reviewed["id"]),
                         expected_revision=item.revision, decision=non_duplicate_decision, reason=None)
    assert not next(row for row in read_item_reviews(db, batch.id)["items"]
                    if row["item_id"] == str(item.id))["valid"]
    approval = decide_item(db, batch.id, item.id, S5ItemDecisionRequest(
        expected_revision=item.revision, decision="approved", route="library_only"))
    selection = _selection(item, approval["question_event_id"])
    assert preflight_commit(db, batch.id, S6PreflightRequest(items=[selection]))["summary"]["blocked"] == 0
    result = commit_import(db, batch.id, S6CommitRequest(
        operation_id=uuid.uuid4(), items=[selection]))
    assert result["count"] == 1


def test_selected_exact_duplicates_and_http_contract(db):
    batch, first, _ = _case(db)
    second = _second_item(db, batch, first)
    second.payload = {**second.payload, "content": dict(first.payload["content"])}
    db.flush()
    # S3 ordinarily removes batch duplicates. Verify S6 still catches a later edit.
    from app.services.question_import_s4_review import _candidate_signature
    from app.models import QuestionImportCatalogCheck
    check = db.scalar(select(QuestionImportCatalogCheck).where(
        QuestionImportCatalogCheck.item_id == second.id))
    check.candidate_signature = _candidate_signature(db, batch.id, second)
    db.flush()
    first_saved = decide_item(db, batch.id, first.id, S5ItemDecisionRequest(
        expected_revision=first.revision, decision="approved", route="library_only"))
    second_saved = decide_item(db, batch.id, second.id, S5ItemDecisionRequest(
        expected_revision=second.revision, decision="approved", route="library_only"))
    request = S6PreflightRequest(items=[
        _selection(first, first_saved["question_event_id"]),
        _selection(second, second_saved["question_event_id"]),
    ])
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).post(
            f"/api/v1/question-imports/{batch.id}/s6/preflight",
            json=request.model_dump(mode="json"))
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200
    result = response.json()
    assert result["summary"]["blocked"] == 2
    assert all("EXACT_DUPLICATE_IN_SELECTION" in _codes(row) for row in result["items"])
