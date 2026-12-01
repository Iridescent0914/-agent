from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO

import httpx
import pymupdf as fitz
import pytest
from pypdf import PdfWriter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import engine
from app.models import QuestionImportItem
from app.services.question_import import ImportProblem, add_candidate, create_batch
from app.services.question_import_s2 import PageUnit, candidate_from_question, ModelQuestion
from app.services.question_import_s3_separate import (
    QwenSeparateAnswerProvider, _adapt_incomplete_answer_unit, _recover_answer_prefix,
    decode_answer_response,
    process_separate_answers_one,
    start_separate_answers, validate_answer_output,
)
from app.services.question_import_s3_pages import plan_answer_units
from app.services.question_import_s3 import reconcile_source_answers
import app.services.question_import_s3 as reconciliation_service
import app.services.question_import_s3_separate as separate_service


@pytest.fixture
def db():
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, expire_on_commit=False,
                          join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def _pdf(page_count: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=612, height=792)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_unknown_answer_recognition_cost_allows_manual_retry(db, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf())])
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {"global_dedupe": {"status": "completed"}}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    state = dict(batch.checkpoint["s3"]["separate_answers"])
    state.update({"status": "failed", "cost_unknown": True, "calls": 3,
                  "estimated_cny": 0.2, "error_code": "MODEL_REQUEST_FAILED"})
    batch.checkpoint = {**batch.checkpoint, "s3": {**batch.checkpoint["s3"], "separate_answers": state}}
    with pytest.raises(ImportProblem) as blocked:
        start_separate_answers(db, batch.id, budget_cny=2, automatic=True)
    assert blocked.value.code == "S3_ANSWER_COST_UNKNOWN"
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    resumed = batch.checkpoint["s3"]["separate_answers"]
    assert resumed["status"] == "queued" and resumed["cost_unknown"] is False
    assert resumed["calls"] == 3 and resumed["estimated_cny"] == 0.2
    assert resumed["unknown_cost_retries"][-1]["prior_error_code"] == "MODEL_REQUEST_FAILED"


def _text_pdf(*pages: tuple[str, bool]) -> bytes:
    document = fitz.open()
    for content, drawing in pages:
        page = document.new_page()
        page.insert_text((72, 72), content)
        if drawing:
            page.draw_line((72, 100), (180, 100))
    data = document.tobytes()
    document.close()
    return data


def test_answer_plan_keeps_all_pages_for_model(tmp_path):
    pdf = tmp_path / "answers.pdf"
    pdf.write_bytes(_text_pdf(("1. x=2", False),
                              ("2. B", False),
                              ("3. answer with figure", True),
                              ("4. D", False)))
    units = plan_answer_units(pdf, pages_per_unit=4, overlap=1)
    assert [(unit["first_page"], unit["core_last_page"], unit["last_page"])
            for unit in units] == [(1, 4, 4)]
    assert all("method" not in unit and "local_answers" not in unit for unit in units)


def test_model_plan_does_not_add_a_call_for_trailing_overlap(tmp_path):
    pdf = tmp_path / "answers.pdf"
    pdf.write_bytes(_pdf(5))
    units = plan_answer_units(pdf, pages_per_unit=4, overlap=1)
    assert [(unit["first_page"], unit["last_page"], unit["core_last_page"])
            for unit in units] == [(1, 5, 5)]


def test_answer_context_omitted_only_at_clear_boundary(tmp_path):
    pdf = tmp_path / "answers.pdf"
    prefix = [("1. A", True), ("2. B", True), ("3. C", True)]
    pdf.write_bytes(_text_pdf(*prefix, ("4. D.", True), ("5. E", True), ("6. F", True)))
    units = plan_answer_units(pdf, pages_per_unit=4, overlap=1)
    assert units[0]["last_page"] == 4

    pdf.write_bytes(_text_pdf(*prefix, ("4. D", True), ("5. E", True), ("6. F", True)))
    units = plan_answer_units(pdf, pages_per_unit=4, overlap=1)
    assert units[0]["last_page"] == 5

    pdf.write_bytes(_text_pdf(*prefix, ("4. D continues", True),
                              ("第五讲", True), ("6. F", True)))
    units = plan_answer_units(pdf, pages_per_unit=4, overlap=1)
    assert units[0]["last_page"] == 5


def test_clear_text_answer_is_sent_to_model(db, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()),
        ("answers", "answers.pdf", _text_pdf(("1. 2", False)))])
    item = _candidate(batch, db, "1", "one plus one")
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(separate_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    class MockProvider:
        calls = 0

        def extract(self, _pdf_data, *, page_count, core_page_count, capture_response=None):
            type(self).calls += 1
            return validate_answer_output({"complete": True, "source_answers": [
                {"original_number": "1", "answer_text": "2",
                 "page_start": 1, "page_end": 1}]}, page_count), {
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
                "response_id": "model-answer", "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", MockProvider)
    assert process_separate_answers_one() is True
    db.refresh(batch)
    db.refresh(item)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["status"] == "completed" and state["calls"] == 1
    assert state.get("cost_unknown") is not True
    assert state["units"][0]["cost_estimate_basis"] == "submitted_pdf_pages"
    assert state["units"][0]["estimated_cny"] is not None
    assert MockProvider.calls == 1
    assert "method" not in state["units"][0]
    assert item.payload["answers"][0]["text"] == "2"
    assert item.payload["answers"][0]["teacher_confirmed"] is False


def test_answer_parallel_window_respects_three_call_and_budget_limits(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", 3)
    monkeypatch.setattr(settings, "question_import_s2_max_calls", 3)
    monkeypatch.setattr(settings, "question_import_s2_pdf_page_price_cny", 0.0)
    monkeypatch.setattr(settings, "question_import_s2_output_million_price_cny", 0.0)
    units = [{"status": "pending", "first_page": first, "last_page": first + 3}
             for first in (1, 5, 9)]
    state = {"units": units, "calls": 0, "estimated_cny": 0.0, "budget_cny": 0.16}
    assert separate_service._answer_parallel_window_size(state) == 3
    state["budget_cny"] = 0.11
    assert separate_service._answer_parallel_window_size(state) == 2
    state["budget_cny"] = 0.04
    assert separate_service._answer_parallel_window_size(state) == 1
    state["budget_cny"] = 0.16
    state["calls"] = 1
    assert separate_service._answer_parallel_window_size(state) == 2


def test_three_answer_page_units_call_model_concurrently_and_commit_in_page_order(db, tmp_path, monkeypatch):
    from threading import Barrier, Lock

    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(get_settings(), "question_import_s2_parallel_units", 3)
    monkeypatch.setattr(separate_service, "plan_answer_units", lambda *_args, **_kwargs: [
        {"index": 0, "first_page": 1, "last_page": 5,
         "core_first_page": 1, "core_last_page": 4, "status": "pending"},
        {"index": 1, "first_page": 5, "last_page": 9,
         "core_first_page": 5, "core_last_page": 8, "status": "pending"},
        {"index": 2, "first_page": 9, "last_page": 10,
         "core_first_page": 9, "core_last_page": 10, "status": "pending"}])
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf(10))])
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {"global_dedupe": {"status": "completed"}}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(separate_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    barrier = Barrier(3)
    lock = Lock()
    calls = []

    class Provider:
        def extract(self, _pdf_data, *, page_count, core_page_count, **_kwargs):
            barrier.wait(timeout=3)
            with lock:
                number = str(1 + 4 * len(calls))
                calls.append(page_count)
            return validate_answer_output({"complete": True, "source_answers": [
                {"original_number": number, "answer_text": number,
                 "page_start": 1, "page_end": 1}]}, page_count), {
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
                "response_id": f"answer-{number}", "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", Provider)
    assert process_separate_answers_one()
    db.refresh(batch)
    assert batch.checkpoint["s3"]["separate_answers"]["status"] == "queued"
    assert process_separate_answers_one()
    assert process_separate_answers_one()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["status"] == "completed" and state["calls"] == 3
    assert len(calls) == 3
    assert [row["source_answers"][0]["page_start"] for row in state["units"]] == [1, 5, 9]


def test_expired_answer_inflight_unit_waits_for_teacher_and_accounts_saved_response(db, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf())])
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {"global_dedupe": {"status": "completed"}}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    state = dict(batch.checkpoint["s3"]["separate_answers"])
    state.update({"status": "processing", "lease_until": (
        datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        "units": [{"index": 0, "first_page": 1, "last_page": 1, "status": "pending"},
                  {"index": 1, "first_page": 2, "last_page": 2, "status": "pending"}],
        "inflight_units": [0, 1],
        "prefetched_errors": {"0": {"code": "MODEL_REQUEST_FAILED", "message": "stale"}}})
    usage = {"prompt_tokens": 100, "completion_tokens": 50}
    separate_service._artifact_path(batch.id, batch.files[1]["file_id"], 1).write_text(
        json.dumps({"output": {}, "meta": {"usage": usage, "response_id": "saved-second"}}),
        encoding="utf-8")
    batch.checkpoint = {**batch.checkpoint, "s3": {**batch.checkpoint["s3"], "separate_answers": state}}
    db.commit()
    assert separate_service._claim(db) is None
    db.commit()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["status"] == "failed" and state.get("cost_unknown") is not True
    assert state["error_code"] == "WORKER_TIMEOUT"
    assert "0" not in state.get("prefetched_errors", {})
    assert state["calls"] == 1
    assert state["estimated_cny"] == separate_service.estimate_cost(usage, pdf_pages=1)


@pytest.mark.parametrize("always_fail", [False, True])
@pytest.mark.parametrize("failure_code", ["MODEL_REQUEST_FAILED", "MODEL_RESPONSE_TIMEOUT"])
def test_answer_request_failure_waits_for_teacher_retry(db, tmp_path, monkeypatch, always_fail, failure_code):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf())])
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {"global_dedupe": {"status": "completed"}}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(separate_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    calls = []

    class Provider:
        def extract(self, _data, **_kwargs):
            calls.append(1)
            if always_fail or len(calls) == 1:
                raise ImportProblem(failure_code, "request timed out")
            return validate_answer_output({"complete": True, "source_answers": []}, 1), {
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
                "response_id": "answer-retry-success", "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", Provider)
    assert process_separate_answers_one()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["status"] == "failed" and state.get("cost_unknown") is not True
    assert state["error_code"] == failure_code
    assert "response_timeout_streak" not in state
    assert state["units"][0]["first_page"] == 1 and state["units"][0]["last_page"] == 1
    assert not process_separate_answers_one()
    assert len(calls) == 1
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    assert process_separate_answers_one()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    if always_fail:
        assert state["status"] == "failed" and len(calls) == 2
        assert state["calls"] == 0
        assert "response_timeout_streak" not in state
    else:
        assert state["status"] == "completed" and len(calls) == 2
        assert state["calls"] == 1


def test_answer_parallel_failure_keeps_paid_later_result_for_retry(db, tmp_path, monkeypatch):
    from threading import Barrier

    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(get_settings(), "question_import_s2_parallel_units", 2)
    monkeypatch.setattr(separate_service, "plan_answer_units", lambda *_args, **_kwargs: [
        {"index": 0, "first_page": 1, "last_page": 5,
         "core_first_page": 1, "core_last_page": 4, "status": "pending"},
        {"index": 1, "first_page": 5, "last_page": 6,
         "core_first_page": 5, "core_last_page": 6, "status": "pending"}])
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf(6))])
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {"global_dedupe": {"status": "completed"}}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(separate_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    barrier = Barrier(2)
    calls = []

    class Provider:
        def extract(self, _data, *, page_count, core_page_count, capture_response):
            barrier.wait(timeout=3)
            calls.append(page_count)
            if page_count == 5:
                capture_response({"id": "paid-failed-answer", "usage": {
                    "prompt_tokens": 100, "completion_tokens": 30,
                    "x_tools": {"pdf_page_parser": {"count": page_count}}}}, 1.0)
                raise ImportProblem("MODEL_OUTPUT_TRUNCATED", "first answer unit incomplete")
            return validate_answer_output({"complete": True, "source_answers": [],
                                           "unresolved_fragments": []}, page_count), {
                "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                          "x_tools": {"pdf_page_parser": {"count": page_count}}},
                "response_id": str(uuid.uuid4()), "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", Provider)
    assert process_separate_answers_one()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["status"] == "failed" and state["calls"] == 2
    assert separate_service._artifact_path(batch.id, batch.files[1]["file_id"], 1).is_file()
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    assert process_separate_answers_one()
    assert process_separate_answers_one()
    assert process_separate_answers_one()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["status"] == "completed" and state["calls"] == 4
    assert sorted(calls) == [2, 2, 2, 5]


def _candidate(batch, db, number: str, text: str):
    question = ModelQuestion(original_number=number, question_text=text,
                             page_start=1, page_end=1)
    return add_candidate(db, batch, candidate_from_question(
        batch.files[0]["file_id"], question, PageUnit(0, 1, 1, 1, 1)))


def _configure(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")


def test_answer_only_provider_keeps_source_evidence_and_rejects_bad_pages(monkeypatch):
    captured = {}

    def respond(request: httpx.Request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"id": "answers-1", "choices": [{"finish_reason": "stop",
            "message": {"content": json.dumps({"complete": True, "source_answers": [
                {"original_number": "1", "answer_text": "2", "page_start": 1, "page_end": 1}],
                "unresolved_fragments": []}, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                      "x_tools": {"pdf_page_parser": {"count": 1}}}})

    monkeypatch.setattr(separate_service, "get_settings", lambda: Settings(
        question_import_s2_api_key="test-only",
        question_import_s2_base_url="https://example.invalid/compatible-mode/v1"))
    output, meta = QwenSeparateAnswerProvider(transport=httpx.MockTransport(respond)).extract(
        _pdf(), page_count=1, core_page_count=1)
    assert output.source_answers[0].answer_text == "2"
    assert meta["response_id"] == "answers-1"
    prompt = captured["messages"][0]["content"][1]["text"]
    assert "不要把解题步骤" in prompt
    assert "只输出主体页开始" in prompt
    assert "此类已记录的图形答案不算页段未完成" in prompt
    assert "后续上下文页新开始的题目不影响 complete" in prompt
    assert "questions" not in captured["response_format"]["json_schema"]["schema"]["properties"]
    graphic_answer = validate_answer_output({"complete": True, "source_answers": [],
        "unresolved_fragments": [{"page": 1, "text": "第 2 题（1）图形答案",
                                  "reason": "原页只有图形，无法可靠转录"}]}, 1)
    assert graphic_answer.unresolved_fragments[0].page == 1
    with pytest.raises(ImportProblem) as bad_page:
        validate_answer_output({"complete": True, "source_answers": [
            {"answer_text": "2", "page_start": 2, "page_end": 2}]}, 1)
    assert bad_page.value.code == "INVALID_MODEL_PAGE"
    with pytest.raises(ImportProblem) as extra_field:
        validate_answer_output({"complete": True, "source_answers": [], "questions": []}, 1)
    assert extra_field.value.code == "INVALID_MODEL_OUTPUT"
    with pytest.raises(ImportProblem) as truncated:
        decode_answer_response({"choices": [{"finish_reason": "length", "message": {
            "content": '{"complete":true,"source_answers":[]}'}}]}, page_count=1, elapsed=1)
    assert truncated.value.code == "MODEL_OUTPUT_TRUNCATED"


def test_separate_answer_worker_links_only_unique_number_to_answer_file(db, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf())])
    first = _candidate(batch, db, "1", "计算一加一")
    _candidate(batch, db, "2", "计算二加二")
    _candidate(batch, db, "2", "计算另一题")
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {"auto_global_dedupe": True},
                        "s3": {"global_dedupe": {"status": "completed"}}}
    with pytest.raises(ImportProblem) as wrong_token:
        start_separate_answers(db, batch.id, budget_cny=2, operator_token="wrong")
    assert wrong_token.value.code == "S2_OPERATOR_REQUIRED"
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()

    def session_factory():
        return Session(bind=connection, expire_on_commit=False,
                       join_transaction_mode="create_savepoint")

    monkeypatch.setattr(separate_service, "SessionLocal", session_factory)

    class MockProvider:
        def extract(self, _pdf_data, *, page_count, core_page_count, capture_response=None):
            assert (page_count, core_page_count) == (1, 1)
            return validate_answer_output({"complete": True, "source_answers": [
                {"original_number": "1", "answer_text": "2", "page_start": 1, "page_end": 1},
                {"original_number": "2", "answer_text": "4", "page_start": 1, "page_end": 1}],
                "unresolved_fragments": [{"page": 1, "text": "第 3 题图形答案",
                                          "reason": "原页只有图形，无法可靠转录"}]}, 1), {
                "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                          "x_tools": {"pdf_page_parser": {"count": 1}}},
                "response_id": "separate-1", "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", MockProvider)
    def broken_local_plan(*_args, **_kwargs):
        raise KeyError("unexpected PDF layout")

    monkeypatch.setattr(separate_service, "plan_answer_units", broken_local_plan)
    assert process_separate_answers_one() is True
    db.refresh(batch)
    db.refresh(first)
    state = batch.checkpoint["s3"]["separate_answers"]
    result = batch.checkpoint["s3"]["source_answer_reconciliation"]
    assert state["status"] == "completed" and state["calls"] == 1
    assert state["units"][0]["unresolved_fragments"][0]["text"] == "第 3 题图形答案"
    assert result["source_answer_count"] == 2
    assert result["linked_question_count"] == 1
    assert result["unassigned_answers"][0]["reason"] == "repeated_question_number"
    answer = first.payload["answers"][0]
    assert answer["teacher_confirmed"] is False
    assert answer["evidence"][0]["file_id"] == batch.files[1]["file_id"]
    assert first.payload["selected_answer_id"] == answer["answer_id"]
    first.revision = 4
    first.payload = {**first.payload, "revision": 4}
    db.flush()
    rematched = reconcile_source_answers(db, batch.id, force=True)
    assert rematched["linked_answer_count"] == 1
    assert first.revision == 4
    assert first.payload["answers"][0] == answer
    assert process_separate_answers_one() is False
    assert len(list(db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch.id)))) == 3


def test_repeated_numbers_match_only_with_same_explicit_exercise_section(db, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf())])
    first = _candidate(batch, db, "1", "第一讲的题目")
    second = _candidate(batch, db, "1", "第二讲的题目")
    second.payload = {**second.payload, "source": {**second.payload["source"], "page_start": 2}}
    source_id = batch.files[1]["file_id"]
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {"separate_answers": {
        "status": "completed", "version": "test", "units": [{"source_answers": [
            {"original_number": "1", "subquestion_number": None, "text": "第一讲答案",
             "page_start": 3, "source_file_id": source_id,
             "question_excerpt": "第二讲的题目"},
            {"original_number": "1", "subquestion_number": None, "text": "第二讲答案",
             "page_start": 4, "source_file_id": source_id},
        ]}]}}}
    monkeypatch.setattr(reconciliation_service, "_source_sections", lambda _batch, role: (
        {1: "l7-1", 2: "l7-2"} if role == "questions" else {3: "l7-1", 4: "l7-2"}))
    db.flush()

    result = reconcile_source_answers(db, batch.id, force=True)
    db.flush()
    db.refresh(first)
    db.refresh(second)
    assert result["linked_question_count"] == 2
    assert first.payload["answers"][0]["text"] == "第一讲答案"
    assert second.payload["answers"][0]["text"] == "第二讲答案"


def test_invalid_paid_answer_response_is_recorded_before_explicit_retry(db, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf())])
    item = _candidate(batch, db, "1", "计算一加一")
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {"auto_global_dedupe": True},
                        "s3": {"global_dedupe": {"status": "completed"}}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()

    def session_factory():
        return Session(bind=connection, expire_on_commit=False,
                       join_transaction_mode="create_savepoint")

    monkeypatch.setattr(separate_service, "SessionLocal", session_factory)

    class InvalidProvider:
        def extract(self, _pdf_data, *, page_count, core_page_count, capture_response=None):
            capture_response({"id": "paid-invalid", "choices": [{"finish_reason": "stop",
                "message": {"content": '{"complete":true,"source_answers":[],"questions":[]}'}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30}}, 1.0)
            raise ImportProblem("INVALID_MODEL_OUTPUT", "答案文件模型返回多余字段")

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", InvalidProvider)
    assert process_separate_answers_one() is True
    db.refresh(batch)
    db.refresh(item)
    assert batch.checkpoint["s3"]["separate_answers"]["status"] == "failed"
    assert batch.checkpoint["s3"]["separate_answers"]["calls"] == 1
    assert batch.checkpoint["s3"]["separate_answers"].get("cost_unknown") is not True
    assert not item.payload["answers"]
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()

    class ValidProvider:
        def extract(self, _pdf_data, *, page_count, core_page_count, capture_response=None):
            return validate_answer_output({"complete": True, "source_answers": [
                {"original_number": "1", "answer_text": "2", "page_start": 1, "page_end": 1}]}, 1), {
                "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                          "x_tools": {"pdf_page_parser": {"count": 1}}},
                "response_id": "paid-valid", "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", ValidProvider)
    assert process_separate_answers_one() is True
    db.refresh(batch)
    db.refresh(item)
    assert batch.checkpoint["s3"]["separate_answers"]["calls"] == 2
    assert batch.checkpoint["s3"]["separate_answers"]["status"] == "completed"
    assert item.payload["answers"][0]["text"] == "2"


@pytest.mark.parametrize("failure_code", ["INCOMPLETE_MODEL_OUTPUT", "MODEL_OUTPUT_TRUNCATED"])
def test_incomplete_answer_retry_splits_failed_core_and_keeps_completed_unit(
        db, tmp_path, monkeypatch, failure_code):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(get_settings(), "question_import_s2_parallel_units", 1)
    monkeypatch.setattr(get_settings(), "question_import_s2_pages_per_unit", 4)
    monkeypatch.setattr(get_settings(), "question_import_s2_overlap_pages", 1)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf(6))])
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {"auto_global_dedupe": True},
                        "s3": {"global_dedupe": {"status": "completed"}}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(separate_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    class Provider:
        calls = []

        def extract(self, _pdf_data, *, page_count, core_page_count, capture_response=None):
            self.calls.append((page_count, core_page_count))
            if len(self.calls) == 2:
                capture_response({"id": "paid-incomplete", "usage": {
                    "prompt_tokens": 100, "completion_tokens": 30,
                    "x_tools": {"pdf_page_parser": {"count": page_count}}}}, 1.0)
                raise ImportProblem(failure_code, "答案页段未完整转录")
            return validate_answer_output({"complete": True, "source_answers": [],
                                           "unresolved_fragments": []}, page_count), {
                "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                          "x_tools": {"pdf_page_parser": {"count": page_count}}},
                "response_id": f"answer-{len(self.calls)}", "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", Provider)
    assert process_separate_answers_one() is True
    assert process_separate_answers_one() is True
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["status"] == "failed" and state["calls"] == 2
    assert [unit["status"] for unit in state["units"]] == ["completed", "pending"]

    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert [(unit["core_first_page"], unit["core_last_page"]) for unit in state["units"]] == [
        (1, 4), (5, 5), (6, 6)]
    assert state["recovery_history"][-1]["action"] == "split_core"
    assert process_separate_answers_one() is True
    assert process_separate_answers_one() is True
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    expected_calls = ([(5, 4), (2, 2), (2, 1), (1, 1)]
                      if failure_code == "INCOMPLETE_MODEL_OUTPUT"
                      else [(5, 4), (2, 2), (1, 1), (1, 1)])
    assert Provider.calls == expected_calls
    assert state["status"] == "completed" and state["calls"] == 4
    assert batch.checkpoint["s3"]["source_answer_reconciliation"]["source_answer_count"] == 0


def test_incomplete_answer_retry_reuses_explicitly_complete_prefix(db, tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch = create_batch(db, source_mode="separate", files=[
        ("questions", "questions.pdf", _pdf()), ("answers", "answers.pdf", _pdf(4))])
    batch.status = "review_pending"
    batch.stage = "s2_completed"
    batch.checkpoint = {"s2": {}, "s3": {}}
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(separate_service, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    class Provider:
        calls = []

        def extract(self, _pdf_data, *, page_count, core_page_count, capture_response=None):
            self.calls.append((page_count, core_page_count))
            if len(self.calls) == 1:
                body = {"id": "partial-1", "choices": [{"finish_reason": "stop", "message": {
                    "content": json.dumps({"complete": False, "incomplete_from_page": 3,
                        "source_answers": [{"original_number": "1", "answer_text": "A",
                                            "page_start": 1, "page_end": 1},
                                           {"original_number": "2", "answer_text": "B",
                                            "page_start": 2, "page_end": 2}],
                        "unresolved_fragments": []})}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                              "x_tools": {"pdf_page_parser": {"count": page_count}}}}
                capture_response(body, 1.0)
                raise ImportProblem("INCOMPLETE_MODEL_OUTPUT", "后半段未完整转录")
            return validate_answer_output({"complete": True, "source_answers": [
                {"original_number": "3", "answer_text": "C", "page_start": 1, "page_end": 1}],
                "unresolved_fragments": []}, page_count), {
                    "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                              "x_tools": {"pdf_page_parser": {"count": page_count}}},
                    "response_id": "suffix-1", "elapsed_seconds": 1.0}

    monkeypatch.setattr(separate_service, "QwenSeparateAnswerProvider", Provider)
    assert process_separate_answers_one() is True
    db.refresh(batch)
    assert batch.checkpoint["s3"]["separate_answers"]["status"] == "failed"
    start_separate_answers(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert state["recovery_history"][-1]["action"] == "resume_from_page"
    assert [(unit["core_first_page"], unit["core_last_page"])
            for unit in state["units"]] == [(1, 2), (3, 4)]
    assert process_separate_answers_one() is True
    db.refresh(batch)
    state = batch.checkpoint["s3"]["separate_answers"]
    assert Provider.calls == [(4, 4), (2, 2)]
    assert state["calls"] == 2 and state["status"] == "completed"
    assert [answer["page_start"] for unit in state["units"]
            for answer in unit["source_answers"]] == [1, 2, 3]


def test_partial_retry_keeps_cross_page_answer_in_suffix(tmp_path):
    artifact = tmp_path / "partial.json"
    artifact.write_text(json.dumps({"raw_response": {"id": "partial", "choices": [{
        "finish_reason": "stop", "message": {"content": json.dumps({
            "complete": False, "incomplete_from_page": 3,
            "source_answers": [
                {"original_number": "1", "answer_text": "A", "page_start": 1, "page_end": 1},
                {"original_number": "2", "answer_text": "partial", "page_start": 2, "page_end": 3}],
            "unresolved_fragments": []})}}]}}), encoding="utf-8")
    unit = {**PageUnit(0, 1, 4, 1, 4).__dict__, "status": "pending"}
    state = {"error_code": "INCOMPLETE_MODEL_OUTPUT", "source_file_id": str(uuid.uuid4()),
             "units": [unit]}
    assert _recover_answer_prefix(state, unit, artifact) is True
    assert [(row["core_first_page"], row["core_last_page"])
            for row in state["units"]] == [(1, 1), (2, 4)]
    assert [row["text"] for row in state["units"][0]["source_answers"]] == ["A"]


def test_partial_retry_does_not_skip_a_page_without_evidence(tmp_path):
    artifact = tmp_path / "partial.json"
    artifact.write_text(json.dumps({"raw_response": {"id": "partial", "choices": [{
        "finish_reason": "stop", "message": {"content": json.dumps({
            "complete": False, "incomplete_from_page": 3,
            "source_answers": [{"original_number": "1", "answer_text": "A",
                                "page_start": 1, "page_end": 1}],
            "unresolved_fragments": []})}}]}}), encoding="utf-8")
    unit = {**PageUnit(0, 1, 4, 1, 4).__dict__, "status": "pending"}
    state = {"error_code": "INCOMPLETE_MODEL_OUTPUT", "source_file_id": str(uuid.uuid4()),
             "units": [unit]}
    assert _recover_answer_prefix(state, unit, artifact) is False
    assert state["units"] == [unit]


def test_single_page_answer_retry_extends_context_or_requires_review(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    batch_id, file_id = uuid.uuid4(), str(uuid.uuid4())
    unit = {**PageUnit(0, 1, 2, 1, 1).__dict__, "status": "pending"}
    state = {"error_code": "INCOMPLETE_MODEL_OUTPUT", "failed_unit_index": 0,
             "page_count": 5, "units": [unit]}
    _adapt_incomplete_answer_unit(state, batch_id, file_id)
    assert state["units"][0]["last_page"] == 4
    assert state["recovery_history"][-1]["action"] == "extend_context"

    state["error_code"] = "MODEL_OUTPUT_TRUNCATED"
    _adapt_incomplete_answer_unit(state, batch_id, file_id)
    assert state["units"][0]["last_page"] == 1
    assert state["recovery_history"][-1]["action"] == "remove_context"

    state["error_code"] = "INCOMPLETE_MODEL_OUTPUT"
    state["units"][0]["last_page"] = 5
    with pytest.raises(ImportProblem) as no_more_pages:
        _adapt_incomplete_answer_unit(state, batch_id, file_id)
    assert no_more_pages.value.code == "S3_ANSWER_REVIEW_REQUIRED"


@pytest.mark.parametrize("code,expected_pages", [
    ("MODEL_REQUEST_FAILED", [4]),
    ("MODEL_RESPONSE_TIMEOUT", [4]),
    ("MODEL_CONNECT_TIMEOUT", [4]),
    ("MODEL_INPUT_TOO_LARGE", [2, 2]),
])
def test_answer_manual_retry_shrinks_only_for_content_failure(tmp_path, monkeypatch, code, expected_pages):
    _configure(monkeypatch, tmp_path)
    state = {"error_code": code, "failed_unit_index": 0, "page_count": 4,
             "units": [{**PageUnit(0, 1, 4, 1, 4).__dict__, "status": "pending"}]}
    _adapt_incomplete_answer_unit(state, uuid.uuid4(), str(uuid.uuid4()))
    assert [row["last_page"] - row["first_page"] + 1 for row in state["units"]] == expected_pages
    if code == "MODEL_RESPONSE_TIMEOUT":
        _adapt_incomplete_answer_unit(state, uuid.uuid4(), str(uuid.uuid4()))
        assert [row["last_page"] - row["first_page"] + 1 for row in state["units"]] == [4]


@pytest.mark.parametrize("failure,expected", [
    ("connect", "MODEL_CONNECT_TIMEOUT"),
    ("read", "MODEL_RESPONSE_TIMEOUT"),
    ("large", "MODEL_INPUT_TOO_LARGE"),
])
def test_answer_provider_classifies_request_failures(tmp_path, monkeypatch, failure, expected):
    _configure(monkeypatch, tmp_path)

    def respond(request: httpx.Request):
        if failure == "connect":
            raise httpx.ConnectTimeout("connect timed out", request=request)
        if failure == "read":
            raise httpx.ReadTimeout("response timed out", request=request)
        return httpx.Response(413)

    provider = QwenSeparateAnswerProvider(transport=httpx.MockTransport(respond))
    with pytest.raises(ImportProblem) as error:
        provider.extract(_pdf(), page_count=1, core_page_count=1)
    assert error.value.code == expected
