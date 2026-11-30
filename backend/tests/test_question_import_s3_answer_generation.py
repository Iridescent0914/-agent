from __future__ import annotations

from io import BytesIO
import json
from types import SimpleNamespace

import httpx
import pytest
from pypdf import PdfWriter
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import engine
from app.services import question_import as import_service
from app.services import question_import_s3_answer_generation as generation_service
from app.services.question_import import ImportProblem, add_candidate, cancel_batch, create_batch, update_candidate
from app.services.question_import_s3_answer_generation import (
    QwenAnswerGenerationProvider, _groups, process_answer_generation_one,
    start_answer_generation, validate_answers,
)


def _item(number: int):
    return SimpleNamespace(id=f"item-{number}", revision=1, payload={
        "content": {"question_text": f"计算 {number}+1", "options": [], "asset_ids": []},
        "extraction": {"subquestions": []}})


def test_answer_output_requires_all_ids_and_rejects_guesses():
    group = _groups([_item(1), _item(2)])[0]["items"]
    valid = [{"item_id": "item-1", "status": "answered", "answer_text": "2", "uncertainty": None},
             {"item_id": "item-2", "status": "uncertain", "answer_text": None,
              "uncertainty": "题图缺失"}]
    assert len(validate_answers({"answers": valid}, group)) == 2
    for invalid in [valid[:1], [valid[0], valid[0]],
                    [{**valid[0], "answer_text": ""}, valid[1]],
                    [valid[0], {**valid[1], "answer_text": "猜测为3"}],
                    [valid[0], {**valid[1], "uncertainty": None}]]:
        with pytest.raises(ImportProblem) as exc:
            validate_answers({"answers": invalid}, group)
        assert exc.value.code == "S3_ANSWER_OUTPUT_INVALID"


def test_provider_sends_only_selected_questions_and_images(monkeypatch):
    group = _groups([_item(1)])[0]["items"]
    group[0]["options"] = [{"key": "C", "text": "1.2×10^8"}]
    captured = {}

    def respond(request: httpx.Request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"id": "answer-1", "choices": [{"finish_reason": "stop",
            "message": {"content": json.dumps({"answers": [{"item_id": "item-1", "status": "answered",
                "answer_text": "2", "uncertainty": None}]})}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 30}})

    monkeypatch.setattr(generation_service, "get_settings", lambda: Settings(
        question_import_s2_api_key="test-only",
        question_import_s2_base_url="https://example.invalid/v1"))
    results, meta = QwenAnswerGenerationProvider(transport=httpx.MockTransport(respond)).generate(
        group, {"item-1": [("asset-1", b"png-data")]})
    assert results[0]["answer_text"] == "2"
    assert meta["estimated_cny"] is not None
    content = captured["messages"][0]["content"]
    assert "不写解题过程" in content[0]["text"]
    assert "1.2×10^8" in content[0]["text"]
    assert "逐字核对所选选项" in content[0]["text"]
    assert "不能读成 108" in content[0]["text"]
    assert "选项本身也是题目数据" in content[0]["text"]
    assert "选择题只写选项编号" in content[0]["text"]
    assert content[1]["text"] == "题目 item-1 的图片 asset-1"
    assert content[2]["image_url"]["url"].startswith("data:image/png;base64,")


def test_generation_splits_image_heavy_groups_and_retains_failed_attempts():
    items = [_item(number) for number in range(8)]
    for number, count in [(5, 1), (6, 2), (7, 2)]:
        items[number].payload["content"]["asset_ids"] = [f"asset-{number}-{index}" for index in range(count)]
    original = {"index": 5, "status": "pending", "items": [
        generation_service._groups([item])[0]["items"][0] for item in items],
        "attempts": [{"error_code": "MODEL_RESPONSE_TIMEOUT"}, {"error_code": "MODEL_RESPONSE_TIMEOUT"}]}
    state = {"status": "failed", "error_code": "MODEL_RESPONSE_TIMEOUT", "calls": 7,
             "groups": [{"index": 0, "status": "completed", "items": []}, original,
                        {"index": 6, "status": "pending", "items": []}]}

    generation_service._split_failed_group_for_retry(state)

    assert state["calls"] == 7
    assert state["groups"][0]["status"] == "completed"
    assert state["groups"][-1]["index"] == 6
    replacement = state["groups"][1:-1]
    assert len(replacement) == 3
    assert [len(row["items"]) for row in replacement] == [6, 1, 1]
    assert {entry["item_id"] for row in replacement for entry in row["items"]} == {
        entry["item_id"] for entry in original["items"]}
    assert state["split_groups"][0]["attempts"] == original["attempts"]
    assert state["split_groups"][0]["split_reason"] == "response_timeout"
    assert state["split_groups"][0]["split_into"] == [row["index"] for row in replacement]

    next_state = {"error_code": "MODEL_RESPONSE_TIMEOUT", "groups": [
        {**replacement[0], "attempts": [{"error_code": "MODEL_RESPONSE_TIMEOUT"},
                                       {"error_code": "MODEL_RESPONSE_TIMEOUT"}]}]}
    generation_service._split_failed_group_for_retry(next_state)
    assert [len(row["items"]) for row in next_state["groups"]] == [3, 3]


def test_single_read_timeout_does_not_split_even_if_group_exceeds_targets():
    entries = [_groups([_item(index)])[0]["items"][0] for index in range(3)]
    for entry in entries:
        entry["asset_ids"] = ["asset-a", "asset-b"]
    state = {"error_code": "MODEL_RESPONSE_TIMEOUT", "groups": [{
        "index": 0, "status": "pending", "items": entries,
        "attempts": [{"error_code": "MODEL_RESPONSE_TIMEOUT"}]}]}

    generation_service._split_failed_group_for_retry(state)

    assert len(state["groups"]) == 1
    assert "split_groups" not in state


@pytest.mark.parametrize("error_code", ["MODEL_CONNECTION_TIMEOUT", "MODEL_TRANSPORT_TIMEOUT",
                                          "MODEL_HTTP_ERROR", "MODEL_TRANSPORT_FAILED"])
def test_network_or_unclassified_failure_does_not_split(error_code):
    entries = [_groups([_item(index)])[0]["items"][0] for index in range(8)]
    state = {"error_code": error_code, "groups": [{"index": 0, "status": "pending",
              "items": entries, "attempts": [{"error_code": error_code}]}]}
    generation_service._split_failed_group_for_retry(state)
    assert len(state["groups"]) == 1
    assert "split_groups" not in state


def test_provider_reports_timeout_without_exposing_transport_details(monkeypatch):
    def timeout(_request: httpx.Request):
        raise httpx.ReadTimeout("private upstream detail")

    monkeypatch.setattr(generation_service, "get_settings", lambda: Settings(
        question_import_s2_api_key="test-only",
        question_import_s2_base_url="https://example.invalid/v1"))
    provider = QwenAnswerGenerationProvider(transport=httpx.MockTransport(timeout))
    with pytest.raises(ImportProblem) as raised:
        provider.generate(_groups([_item(1)])[0]["items"], {})
    assert raised.value.code == "MODEL_RESPONSE_TIMEOUT"
    assert "超时" in str(raised.value)
    assert "private upstream detail" not in str(raised.value)
    assert provider.last_elapsed_seconds is not None


@pytest.mark.parametrize("raised_error,expected_code", [
    (httpx.ConnectTimeout("private connection detail"), "MODEL_CONNECTION_TIMEOUT"),
    (httpx.WriteTimeout("private transfer detail"), "MODEL_TRANSPORT_TIMEOUT"),
    (httpx.ConnectError("private network detail"), "MODEL_TRANSPORT_FAILED"),
])
def test_provider_classifies_network_errors_without_split_code(monkeypatch, raised_error, expected_code):
    def fail(_request: httpx.Request):
        raise raised_error

    monkeypatch.setattr(generation_service, "get_settings", lambda: Settings(
        question_import_s2_api_key="test-only",
        question_import_s2_base_url="https://example.invalid/v1"))
    with pytest.raises(ImportProblem) as raised:
        QwenAnswerGenerationProvider(transport=httpx.MockTransport(fail)).generate(
            _groups([_item(1)])[0]["items"], {})
    assert raised.value.code == expected_code
    assert "private" not in str(raised.value)


def test_provider_classifies_http_status_without_split_code(monkeypatch):
    monkeypatch.setattr(generation_service, "get_settings", lambda: Settings(
        question_import_s2_api_key="test-only",
        question_import_s2_base_url="https://example.invalid/v1"))
    provider = QwenAnswerGenerationProvider(transport=httpx.MockTransport(
        lambda _request: httpx.Response(503, text="private upstream detail")))
    with pytest.raises(ImportProblem) as raised:
        provider.generate(_groups([_item(1)])[0]["items"], {})
    assert raised.value.code == "MODEL_HTTP_ERROR"
    assert "HTTP 503" in str(raised.value)
    assert "private upstream detail" not in str(raised.value)


@pytest.fixture
def db():
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def _pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("source_mode", ["questions_only", "combined", "separate"])
def test_generation_preserves_existing_answer_and_needs_teacher_review(db, tmp_path, monkeypatch, source_mode):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    files = [("questions", "questions.pdf", _pdf())]
    if source_mode == "separate":
        files.append(("answers", "answers.pdf", _pdf()))
    batch = create_batch(db, source_mode=source_mode, files=files)
    batch.owner_scope = "s3-answer-generation-test"
    monkeypatch.setattr(generation_service, "OWNER_SCOPE", "s3-answer-generation-test")
    monkeypatch.setattr(import_service, "OWNER_SCOPE", "s3-answer-generation-test")
    first = add_candidate(db, batch, {"content": {"question_text": "计算1+1", "options": [], "asset_ids": []},
                                      "answers": [], "teacher_decision": "pending"})
    second = add_candidate(db, batch, {"content": {"question_text": "计算2+2", "options": [], "asset_ids": []},
                                       "answers": [{"answer_id": "existing-1", "answer_source": "teacher_entered" if source_mode == "questions_only" else "source_extracted",
                                                    "text": "4", "evidence": [], "teacher_confirmed": False}],
                                       "selected_answer_id": "existing-1", "teacher_decision": "pending"})
    third = add_candidate(db, batch, {"content": {"question_text": "计算3+3", "options": [], "asset_ids": []},
                                      "answers": [], "teacher_decision": "pending"})
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    s3 = {"global_dedupe": {"status": "completed"}}
    if source_mode != "questions_only":
        s3["source_answer_reconciliation"] = {"unassigned_answers": []}
    if source_mode == "separate":
        s3["separate_answers"] = {"status": "completed", "auto_answer_matching": False}
    batch.checkpoint = {"s3": s3}
    start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test",
                            item_ids=[first.id])
    db.commit()
    assert [entry["item_id"] for entry in batch.checkpoint["s3"]["answer_generation"]["groups"][0]["items"]] == [str(first.id)]
    with pytest.raises(ImportProblem):
        update_candidate(db, batch.id, first.id, expected_revision=first.revision,
                         changes={"teacher_answer_text": "2"})

    connection = db.get_bind()
    monkeypatch.setattr(generation_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    class StubProvider:
        last_response = None

        def generate(self, group, images):
            return ([{"item_id": group[0]["item_id"], "status": "answered", "answer_text": "2",
                     "uncertainty": None}],
                    {"usage": {"prompt_tokens": 100, "completion_tokens": 30},
                     "estimated_cny": 0.01, "elapsed_seconds": 0.1, "response_id": "stub-1"})

    monkeypatch.setattr(generation_service, "QwenAnswerGenerationProvider", StubProvider)
    assert process_answer_generation_one() is True
    db.expire_all()
    db.refresh(first)
    db.refresh(second)
    db.refresh(third)
    assert first.payload["answers"][0]["answer_source"] == "model_generated"
    assert first.payload["answers"][0]["teacher_confirmed"] is False
    assert first.payload["precheck_status"] == "not_run"
    assert first.payload["selected_answer_id"] == first.payload["answers"][0]["answer_id"]
    assert second.payload["answers"][0]["text"] == "4"
    assert second.payload["answers"][0]["answer_source"] == ("teacher_entered" if source_mode == "questions_only" else "source_extracted")
    assert third.payload["answers"] == []
    with pytest.raises(ImportProblem) as forged:
        update_candidate(db, batch.id, first.id, expected_revision=first.revision,
                         changes={"answers": [{**first.payload["answers"][0], "teacher_confirmed": True}]})
    assert forged.value.code == "INVALID_CANDIDATE"
    assert process_answer_generation_one() is False
    start_answer_generation(db, batch.id, budget_cny=2, operator_token="operator-test")
    assert [entry["item_id"] for entry in batch.checkpoint["s3"]["answer_generation"]["groups"][-1]["items"]] == [str(third.id)]


def test_cancel_during_answer_generation_discards_late_answer(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    batch = create_batch(db, source_mode="questions_only", files=[
        ("questions", "questions.pdf", _pdf())])
    batch.owner_scope = "s3-answer-generation-cancel-test"
    monkeypatch.setattr(generation_service, "OWNER_SCOPE", batch.owner_scope)
    monkeypatch.setattr(import_service, "OWNER_SCOPE", batch.owner_scope)
    item = add_candidate(db, batch, {"content": {"question_text": "计算 1+1", "options": [],
                                                "asset_ids": []}, "answers": [],
                                     "teacher_decision": "pending"})
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s3": {"global_dedupe": {"status": "completed"}}}
    start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test",
                            item_ids=[item.id])
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(generation_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    class Provider:
        last_response = None

        def generate(self, group, _images):
            with Session(bind=connection, expire_on_commit=False,
                         join_transaction_mode="create_savepoint") as cancelling:
                cancel_batch(cancelling, batch.id)
                cancelling.commit()
            return ([{"item_id": group[0]["item_id"], "status": "answered",
                     "answer_text": "2", "uncertainty": None}],
                    {"usage": {}, "estimated_cny": 0.01, "response_id": "late-answer"})

    monkeypatch.setattr(generation_service, "QwenAnswerGenerationProvider", Provider)
    assert process_answer_generation_one() is True
    db.expire_all()
    assert db.get(type(batch), batch.id).status == "cancelled"
    assert db.get(type(item), item.id).payload["answers"] == []


@pytest.mark.parametrize("source_mode", ["combined", "separate"])
def test_generation_waits_for_source_answer_matching(db, tmp_path, monkeypatch, source_mode):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    files = [("questions", "questions.pdf", _pdf())]
    if source_mode == "separate":
        files.append(("answers", "answers.pdf", _pdf()))
    batch = create_batch(db, source_mode=source_mode, files=files)
    batch.owner_scope = "s3-answer-generation-reject"
    monkeypatch.setattr(generation_service, "OWNER_SCOPE", "s3-answer-generation-reject")
    monkeypatch.setattr(import_service, "OWNER_SCOPE", "s3-answer-generation-reject")
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s3": {"global_dedupe": {"status": "completed"}}}
    with pytest.raises(ImportProblem) as exc:
        start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test")
    assert exc.value.code == "S3_SOURCE_ANSWERS_PENDING"
    s3 = {"global_dedupe": {"status": "completed"},
          "source_answer_reconciliation": {"unassigned_answers": []},
          "answer_model_matching": {"status": "queued"}}
    if source_mode == "separate":
        s3["separate_answers"] = {"status": "completed", "auto_answer_matching": True}
    else:
        batch.checkpoint = {"s2": {"auto_answer_matching": True}, "s3": s3}
    if source_mode == "separate":
        batch.checkpoint = {"s3": s3}
    with pytest.raises(ImportProblem) as matching:
        start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test")
    assert matching.value.code == "S3_SOURCE_ANSWERS_PENDING"
    s3["answer_model_matching"] = {"status": "completed"}
    batch.checkpoint = {**batch.checkpoint, "s3": s3}
    item = add_candidate(db, batch, {"content": {"question_text": "计算1+1", "options": [], "asset_ids": []},
                                     "answers": [], "teacher_decision": "pending"})
    start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test")
    assert batch.checkpoint["s3"]["answer_generation"]["groups"][0]["items"][0]["item_id"] == str(item.id)


def test_unknown_answer_generation_cost_can_be_retried_without_bill_lookup(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "questions.pdf", _pdf())])
    batch.owner_scope = "s3-answer-direct-retry-test"
    monkeypatch.setattr(generation_service, "OWNER_SCOPE", "s3-answer-direct-retry-test")
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    groups = [{"index": 0, "status": "completed", "items": []},
              {"index": 1, "status": "pending", "items": []}]
    batch.checkpoint = {"s3": {"global_dedupe": {"status": "completed"},
        "answer_generation": {"status": "failed", "cost_unknown": True,
                              "error_code": "MODEL_CONNECTION_TIMEOUT", "groups": groups,
                              "calls": 6, "estimated_cny": 0.3, "budget_cny": 1}}}
    with pytest.raises(ImportProblem) as blocked:
        start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test")
    assert blocked.value.code == "S3_ANSWER_RETRY_CONFIRMATION_REQUIRED"
    with pytest.raises(ImportProblem):
        start_answer_generation(db, batch.id, budget_cny=1, operator_token="wrong-token",
                                retry_unknown_cost=True)
    start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test",
                            retry_unknown_cost=True)
    state = batch.checkpoint["s3"]["answer_generation"]
    assert state["cost_unknown"] is False
    assert state["status"] == "queued"
    assert state["estimated_cny"] == pytest.approx(0.3)
    assert state["calls"] == 6
    assert state["unknown_cost_retries"][0]["prior_error_code"] == "MODEL_CONNECTION_TIMEOUT"
    assert state["unknown_cost_retries"][0]["pending_group_indices"] == [1]
    assert [row["status"] for row in state["groups"]] == ["completed", "pending"]

    state["status"] = "paused"
    state["cost_unknown"] = True
    state["groups"][1]["status"] = "completed"
    checkpoint = dict(batch.checkpoint)
    checkpoint["s3"] = {**checkpoint["s3"], "answer_generation": state}
    batch.checkpoint = checkpoint
    start_answer_generation(db, batch.id, budget_cny=1, operator_token="operator-test",
                            retry_unknown_cost=True)
    finished = batch.checkpoint["s3"]["answer_generation"]
    assert finished["status"] == "completed"
    assert finished["calls"] == 6
    assert finished["unknown_cost_retries"][-1]["pending_group_indices"] == []


def test_retry_splits_existing_failed_group_without_repeating_completed_groups(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "questions.pdf", _pdf())])
    batch.owner_scope = "s3-answer-split-retry-test"
    monkeypatch.setattr(generation_service, "OWNER_SCOPE", "s3-answer-split-retry-test")
    batch.status, batch.stage = "review_pending", "s2_completed"
    entries = [generation_service._groups([_item(index)])[0]["items"][0] for index in range(8)]
    for index, image_count in [(5, 1), (6, 2), (7, 2)]:
        entries[index]["asset_ids"] = [f"image-{index}-{number}" for number in range(image_count)]
    batch.checkpoint = {"s3": {"global_dedupe": {"status": "completed"},
        "answer_generation": {"status": "failed", "cost_unknown": True,
                              "error_code": "MODEL_RESPONSE_TIMEOUT", "calls": 7,
                              "estimated_cny": 0.126368, "budget_cny": 2,
                              "groups": [{"index": 0, "status": "completed", "items": []},
                                         {"index": 5, "status": "pending", "items": entries,
                                          "attempts": [{"error_code": "MODEL_RESPONSE_TIMEOUT"},
                                                       {"error_code": "MODEL_RESPONSE_TIMEOUT"}]},
                                         {"index": 6, "status": "pending", "items": []}]}}}

    start_answer_generation(db, batch.id, budget_cny=2, operator_token="operator-test",
                            retry_unknown_cost=True)
    state = batch.checkpoint["s3"]["answer_generation"]
    assert state["status"] == "queued"
    assert state["calls"] == 7
    assert state["estimated_cny"] == pytest.approx(0.126368)
    assert state["groups"][0]["index"] == 0 and state["groups"][0]["status"] == "completed"
    assert [len(row["items"]) for row in state["groups"][1:-1]] == [6, 1, 1]
    assert state["groups"][-1]["index"] == 6
    assert state["split_groups"][0]["index"] == 5
    assert len(state["split_groups"][0]["attempts"]) == 2
    assert state["split_groups"][0]["split_reason"] == "response_timeout"
