"""Import automation tests run exclusively against the isolated test database."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, TextStringObject
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Question, QuestionImportAuditEvent, QuestionImportItem
from app.schemas.question_import_automation import FinalImportRequest
from app.services.question_import import create_batch, ImportProblem
from app.services.question_import_automation import start_automation, pause_automation, process_automation_one, costs
from app.services.question_import_control import usable_answer
from app.services.question_import_final import final_review, confirm_final_import
from tests.test_question_import_s5_preflight import db, _case, _second_item  # noqa: F401

import app.services.question_import_automation as automation
import app.services.question_import_worker as validation
import app.services.question_import_s2_worker as extraction
import app.services.question_import_s3_global as dedupe
import app.services.question_import_s3_answer_generation as generation
import app.services.question_import_s3_labels as labels
import app.services.question_import_s3_answer_match as matching
import app.services.question_import_s3_separate as separate


@pytest.fixture
def configured(db, tmp_path, monkeypatch):
    settings = get_settings()
    for key, value in {"question_import_dir": tmp_path / "imports", "teacher_asset_dir": tmp_path / "formal",
                       "question_import_s2_enabled": True, "question_import_s2_api_key": "test-only",
                       "question_import_s2_operator_token": "operator-test",
                       "question_import_s2_base_url": "https://example.invalid/v1",
                       "question_import_s2_parallel_units": 1,
                       "question_import_s3_label_parallel_groups": 1}.items():
        monkeypatch.setattr(settings, key, value)
    connection = db.connection()
    for module in (automation, validation, extraction, dedupe, generation, labels, matching, separate):
        monkeypatch.setattr(module, "SessionLocal", lambda: Session(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    class PdfProvider:
        def extract(self, _pdf, **kwargs):
            from app.services.question_import_s2 import ModelOutput, ModelQuestion
            return ModelOutput(complete=True, questions=[ModelQuestion(
                original_number=str(index), question_text=f"计算 {index} + {index} 的结果：____。",
                page_start=1, page_end=1, figure_status="no_figure") for index in (1, 2)]), {
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                    "response_id": "offline-extraction", "elapsed_seconds": 0.1}, 0.1

    class DedupProvider:
        def review(self, _context):
            return [], {"estimated_cny": 0.001, "usage": {"prompt_tokens": 100, "completion_tokens": 50}}

    generated = []

    class AnswerProvider:
        def generate(self, entries, _images):
            generated.extend(entry["item_id"] for entry in entries)
            return [{"item_id": entry["item_id"], "status": "answered", "answer_text": "2",
                     "uncertainty": None} for entry in entries], {
                         "estimated_cny": 0.001, "response_id": "offline-answer", "elapsed_seconds": 0.1,
                         "usage": {"prompt_tokens": 100, "completion_tokens": 50}}

    class LabelProvider:
        def suggest(self, entries, allowed, _images):
            return [{"item_id": entry["item_id"], "question_type": "fill_blank", "difficulty": 2,
                     "main_exam_point_id": next(iter(allowed)), "uncertainty": None} for entry in entries], {
                         "estimated_cny": 0.001, "response_id": "offline-label", "elapsed_seconds": 0.1,
                         "usage": {"prompt_tokens": 100, "completion_tokens": 50}}

    monkeypatch.setattr(extraction, "QwenPdfProvider", PdfProvider)
    monkeypatch.setattr(dedupe, "QwenGlobalDedupProvider", DedupProvider)
    monkeypatch.setattr(generation, "QwenAnswerGenerationProvider", AnswerProvider)
    monkeypatch.setattr(labels, "QwenLabelProvider", LabelProvider)
    return generated


def _drain(db, batch):
    workers = (process_automation_one, validation.process_file_validation_one, extraction.process_s2_one,
               dedupe.process_global_dedupe_one, separate.process_separate_answers_one, matching.process_answer_matching_one,
               generation.process_answer_generation_one, labels.process_labels_one)
    for _ in range(60):
        for worker in workers:
            worker()
        db.expire_all()
        if batch.checkpoint.get("automation", {}).get("status") == "ready_for_confirmation":
            return
        assert batch.checkpoint.get("automation", {}).get("status") != "paused", batch.checkpoint
    pytest.fail(f"Automation did not finish: {batch.checkpoint}")


def _start(db, batch, **kwargs):
    result = start_automation(db, batch.id, budget_cny=2, operator_token="operator-test", **kwargs)
    db.commit()
    return result


def _request(view, *, route="library_only"):
    return FinalImportRequest(operation_id=uuid4(), snapshot=view["snapshot"], items=[
        {"item_id": row["id"], "expected_revision": row["revision"], "route": route,
         **({"answer_review_items": [{"item_id": "answer-1", "answer": "2", "accepted_answers": [],
                                        "answer_match_type": "numeric"}]} if route == "direct_pool" else {})}
        for row in view["items"] if row["payload"].get("teacher_decision") != "skipped_duplicate"])


def test_questions_only_from_upload_to_one_final_atomic_import(db, configured):
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    pdf = BytesIO()
    writer.write(pdf)
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "questions.pdf", pdf.getvalue())])
    _start(db, batch)
    run_id = batch.checkpoint["automation"]["run_id"]
    _start(db, batch)
    assert batch.checkpoint["automation"]["run_id"] == run_id
    _drain(db, batch)
    assert len(configured) == 2
    assert "separate_answers" not in batch.checkpoint.get("s3", {})
    assert "answer_model_matching" not in batch.checkpoint.get("s3", {})
    assert db.scalar(select(func.count()).select_from(Question).where(Question.import_batch_id == batch.id)) == 0
    assert db.scalar(select(func.count()).select_from(QuestionImportAuditEvent).where(
        QuestionImportAuditEvent.batch_id == batch.id, QuestionImportAuditEvent.decision == "approved")) == 0
    view = final_review(db, batch.id, refresh=True)
    request = _request(view, route="direct_pool")
    db.commit()
    result = confirm_final_import(db, batch.id, request, actor="teacher-test")
    assert result["count"] == 2
    assert all(row["grading_readiness"] == "machine_ready" for row in result["items"])
    assert confirm_final_import(db, batch.id, request, actor="teacher-test")["replayed"]
    assert db.scalar(select(func.count()).select_from(Question).where(Question.import_batch_id == batch.id)) == 2


def test_existing_unconfirmed_answer_is_not_regenerated(db, configured):
    batch, item, _ = _case(db)
    item.payload = {**item.payload, "answers": [{"answer_id": "existing", "text": "A",
                                               "teacher_confirmed": False, "answer_source": "teacher_entered"}],
                    "selected_answer_id": "existing"}
    _start(db, batch)
    _drain(db, batch)
    assert configured == []
    assert batch.checkpoint["automation"]["steps"]["answers"] == "skipped"
    assert item.payload["answers"][0]["text"] == "A"


def test_mixed_existing_and_missing_answers_only_generates_missing(db, configured):
    batch, item, _ = _case(db)
    second = _second_item(db, batch, item)
    item.payload = {**item.payload, "answers": [{"answer_id": "old", "text": "A", "teacher_confirmed": False}],
                    "selected_answer_id": "old"}
    _start(db, batch)
    _drain(db, batch)
    assert configured == [str(second.id)]
    assert item.payload["answers"][0]["text"] == "A"


def test_pause_prevents_dispatch_until_explicit_resume(db, configured):
    batch, _, _ = _case(db)
    _start(db, batch)
    pause_automation(db, batch.id)
    db.commit()
    assert not process_automation_one()
    assert configured == []
    _start(db, batch, resume=True)
    _drain(db, batch)
    assert len(configured) == 1


def test_pause_queued_answer_task_resumes_without_duplicate_dispatch(db, configured):
    batch, _, _ = _case(db)
    _start(db, batch)
    for _ in range(12):
        process_automation_one()
        db.expire_all()
        if (batch.checkpoint.get("s3", {}).get("answer_generation") or {}).get("status") == "queued":
            break
    assert batch.checkpoint["s3"]["answer_generation"]["status"] == "queued"
    pause_automation(db, batch.id)
    db.commit()
    assert not generation.process_answer_generation_one()
    _start(db, batch, resume=True)
    _drain(db, batch)
    assert len(configured) == 1


def test_separate_source_mode_can_start(db, configured):
    batch, _, _ = _case(db)
    batch.source_mode = "separate"
    db.flush()
    _start(db, batch)
    assert batch.checkpoint["automation"]["total_steps"] == 10


def test_all_skipped_final_confirmation_finishes_without_formal_questions(db, configured):
    batch, _, _ = _case(db)
    _start(db, batch)
    _drain(db, batch)
    view = final_review(db, batch.id, refresh=True)
    request = _request(view, route="skip")
    db.commit()
    result = confirm_final_import(db, batch.id, request, actor="teacher-test")
    assert result["count"] == 0 and result["skipped"] == 1
    assert result["batch_status"] in {"completed", "completed_with_unassigned"}
    assert confirm_final_import(db, batch.id, request, actor="teacher-test")["replayed"]


def test_similar_catalog_question_does_not_block_models_and_is_decided_only_at_end(db, configured):
    from tests.test_question_import_s6_commit import _approve, _request as commit_request
    from app.services.question_import_s6_commit import commit_import
    old_batch, old_item, _ = _case(db)
    approval = _approve(db, old_batch, old_item)
    commit_import(db, old_batch.id, commit_request([(old_item, approval)]))
    batch, item, _ = _case(db)
    item.payload = {**item.payload, "content": {**item.payload["content"],
                                               "question_text": "计算以下算式的结果，并填写答案。"}}
    _start(db, batch)
    _drain(db, batch)
    assert len(configured) == 1
    view = final_review(db, batch.id, refresh=True)
    matches = view["catalog"]["items"][0]["matches"]
    assert matches and all(row["decision"] == "pending" for row in matches)
    request = _request(view)
    db.commit()
    with pytest.raises(ImportProblem) as error:
        confirm_final_import(db, batch.id, request, actor="teacher-test")
    assert error.value.code == "FINAL_REVIEW_REQUIRED"
    view = final_review(db, batch.id, refresh=True)
    request = _request(view)
    from app.schemas.question_import_automation import FinalMatchDecision
    request.items[0].matches = [FinalMatchDecision(match_id=row["id"], decision="not_duplicate")
                               for row in view["catalog"]["items"][0]["matches"]]
    db.commit()
    assert confirm_final_import(db, batch.id, request, actor="teacher-test")["count"] == 1


def test_all_exact_duplicates_can_finish_without_generating_answers(db, configured):
    from tests.test_question_import_s6_commit import _approve, _request as commit_request
    from app.services.question_import_s6_commit import commit_import
    old_batch, old_item, _ = _case(db)
    commit_import(db, old_batch.id, commit_request([(old_item, _approve(db, old_batch, old_item))]))
    batch, _, _ = _case(db)
    _start(db, batch)
    _drain(db, batch)
    assert configured == []
    view = final_review(db, batch.id, refresh=True)
    assert all(row["payload"]["teacher_decision"] == "skipped_duplicate" for row in view["items"])
    request = FinalImportRequest(operation_id=uuid4(), snapshot=view["snapshot"], items=[])
    db.commit()
    result = confirm_final_import(db, batch.id, request, actor="teacher-test")
    assert result["count"] == 0 and result["batch_status"] in {"completed", "completed_with_unassigned"}


def test_final_snapshot_change_rejected_before_teacher_approval(db, configured):
    batch, item, _ = _case(db)
    _start(db, batch)
    _drain(db, batch)
    view = final_review(db, batch.id, refresh=True)
    request = _request(view)
    item.revision += 1
    db.commit()
    with pytest.raises(ImportProblem) as error:
        confirm_final_import(db, batch.id, request, actor="teacher-test")
    assert error.value.code == "FINAL_REVIEW_CHANGED"
    assert db.scalar(select(func.count()).select_from(QuestionImportAuditEvent).where(
        QuestionImportAuditEvent.batch_id == batch.id, QuestionImportAuditEvent.decision == "approved")) == 0


def test_failed_final_set_rolls_back_earlier_review(db, configured):
    batch, first, _ = _case(db)
    second = _second_item(db, batch, first)
    _start(db, batch)
    _drain(db, batch)
    view = final_review(db, batch.id, refresh=True)
    request = _request(view)
    request.items[1].route = "direct_pool"
    request.items[1].answer_review_items = None
    db.commit()
    with pytest.raises((ImportProblem, ValueError)):
        confirm_final_import(db, batch.id, request, actor="teacher-test")
    assert db.scalar(select(func.count()).select_from(Question).where(Question.import_batch_id == batch.id)) == 0
    assert db.scalar(select(func.count()).select_from(QuestionImportAuditEvent).where(
        QuestionImportAuditEvent.batch_id == batch.id, QuestionImportAuditEvent.decision == "approved")) == 0


def test_empty_text_is_not_an_answer_and_dedupe_costs_are_cumulative():
    assert not usable_answer({"answers": [{"text": "  "}], "selected_answer_id": "old"})
    assert usable_answer({"answers": [{"text": "0", "teacher_confirmed": False}]})
    from app.services.question_import_s3_global import _batch_review_spent
    assert _batch_review_spent({"global_dedupe_history": [{"reserved_cny": 0.3}],
                                "global_dedupe": {"estimated_cny": 0.2}}) == pytest.approx(0.5)


def test_teacher_upload_excludes_concurrent_orphan_directory_cleanup(db, configured):
    from app.core.database import engine
    from app.models import ImportTeacher
    teacher = ImportTeacher(id=uuid4(), username="cleanup_" + uuid4().hex[:16], password_hash="test-only")
    db.add(teacher)
    db.flush()
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    pdf = BytesIO()
    writer.write(pdf)
    batch = create_batch(db, source_mode="questions_only", teacher_id=teacher.id,
                         files=[("questions", "teacher.pdf", pdf.getvalue())])
    with engine.begin() as other:
        assert other.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"),
                            {"key": 0x51494D504F5254}) is False
    assert (get_settings().question_import_dir / str(batch.id)).is_dir()


def test_global_model_call_limit_pauses_before_further_dispatch(db, configured, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_max_calls", 1)
    batch, _, _ = _case(db)
    batch.checkpoint = {**batch.checkpoint, "s2": {"calls": 1, "estimated_cny": 0.001}}
    _start(db, batch)
    for _ in range(12):
        process_automation_one()
        db.expire_all()
        if batch.checkpoint["automation"]["status"] == "paused":
            break
    assert batch.checkpoint["automation"]["error_code"] == "AUTOMATION_CALL_LIMIT"
    assert configured == []


def test_paused_automation_adopts_higher_call_limit_on_teacher_resume(db, configured, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_max_calls", 30)
    batch, _, _ = _case(db)
    _start(db, batch)
    assert batch.checkpoint["automation"]["max_calls"] == 30
    pause_automation(db, batch.id)
    db.commit()

    monkeypatch.setattr(settings, "question_import_s2_max_calls", 100)
    _start(db, batch, resume=True)
    db.refresh(batch)
    assert batch.checkpoint["automation"]["max_calls"] == 100
    assert batch.checkpoint["automation"]["status"] == "queued"


def test_http_manual_mutation_is_blocked_and_final_action_is_replayable(db, configured, monkeypatch):
    from contextlib import nullcontext
    from fastapi.testclient import TestClient
    from app.core.database import get_db
    from app.main import app
    import app.services.import_teacher_auth as auth
    monkeypatch.setattr(auth, "SessionLocal", lambda: nullcontext(db))
    app.dependency_overrides[get_db] = lambda: db
    try:
        batch, _, _ = _case(db)
        _start(db, batch)
        client = TestClient(app)
        blocked = client.post(f"/api/v1/question-imports/{batch.id}/s3/start-labels",
                              json={"budget_cny": 2}, headers={"X-Import-S2-Token": "operator-test"})
        assert blocked.status_code == 409 and blocked.json()["code"] == "AUTOMATION_RUNNING"
        _drain(db, batch)
        response = client.post(f"/api/v1/question-imports/{batch.id}/automation/final-review")
        assert response.status_code == 200, response.text
        request = _request(response.json()).model_dump(mode="json")
        first = client.post(f"/api/v1/question-imports/{batch.id}/automation/confirm", json=request)
        assert first.status_code == 200 and first.json()["count"] == 1, first.text
        repeated = client.post(f"/api/v1/question-imports/{batch.id}/automation/confirm", json=request)
        assert repeated.status_code == 200 and repeated.json()["replayed"], repeated.text
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_partial_final_import_keeps_remaining_items_ready(db, configured):
    batch, first, _ = _case(db)
    second = _second_item(db, batch, first)
    _start(db, batch)
    _drain(db, batch)
    view = final_review(db, batch.id, refresh=True)
    request = _request(view)
    request.items = request.items[:1]
    db.commit()
    assert confirm_final_import(db, batch.id, request, actor="teacher-test")["count"] == 1
    assert batch.status == "review_pending"
    assert batch.checkpoint["automation"]["status"] == "ready_for_confirmation"
    remaining = final_review(db, batch.id, refresh=True)
    assert [row["id"] for row in remaining["items"]] == [str(second.id)]
    followup = _request(remaining)
    db.commit()
    assert confirm_final_import(db, batch.id, followup, actor="teacher-test")["count"] == 1
    assert batch.status == "completed"


def test_embedded_choice_options_can_be_confirmed_directly_into_pool(db, configured):
    batch, item, _ = _case(db)
    item.payload = {**item.payload, "content": {**item.payload["content"],
        "question_text": "下面哪个数大于零？\nA. -1\nB. 1", "options": []}}
    _start(db, batch)
    _drain(db, batch)
    view = final_review(db, batch.id, refresh=True)
    request = _request(view, route="direct_pool")
    request.items[0].question_type = "choice"
    request.items[0].answer_text = "B"
    request.items[0].answer_review_items[0].answer = "B"
    request.items[0].answer_review_items[0].answer_match_type = "choice"
    db.commit()
    result = confirm_final_import(db, batch.id, request, actor="teacher-test")
    assert result["count"] == 1 and result["items"][0]["grading_readiness"] == "machine_ready"


def test_completed_extraction_with_unknown_usage_pauses_and_resumes_without_reextracting(db, configured):
    batch, _, _ = _case(db)
    batch.checkpoint = {**batch.checkpoint, "s2": {"calls": 1, "cost_unknown": True}}
    _start(db, batch)
    for _ in range(5):
        process_automation_one()
        db.expire_all()
        if batch.checkpoint["automation"]["status"] == "paused":
            break
    assert batch.checkpoint["automation"]["error_code"] == "MODEL_USAGE_UNKNOWN"
    reserve = batch.checkpoint["automation"]["unknown_reserved_cny"]
    assert reserve > 0 and configured == []
    _start(db, batch, resume=True)
    _drain(db, batch)
    assert batch.checkpoint["s2"]["calls"] == 1
    assert batch.checkpoint["automation"]["unknown_reserved_cny"] == reserve
    assert len(configured) == 1


def test_dedupe_waits_for_orchestrator_budget_dispatch(db, configured):
    batch, item, _ = _case(db)
    _second_item(db, batch, item)
    stages = {**batch.checkpoint["s3"]}
    stages.pop("global_dedupe")
    batch.checkpoint = {**batch.checkpoint, "s3": stages,
                        "s2": {"auto_global_dedupe": True, "budget_cny": 2}}
    _start(db, batch)
    assert not dedupe.process_global_dedupe_one()
    process_automation_one()  # files -> extraction
    process_automation_one()  # extraction -> dedupe
    db.expire_all()
    assert batch.checkpoint["automation"]["step"] == "dedupe"
    assert not dedupe.process_global_dedupe_one()
    process_automation_one()  # allocate the remaining overall budget
    assert dedupe.process_global_dedupe_one()
    _drain(db, batch)


@pytest.fixture(params=["combined", "separate"])
def source_mode(request):
    return request.param


def _source_upload(db, monkeypatch, *, answer_numbers=("1", "2"), uncertain_match=False,
                   mode="combined", answer_pages=1):
    from app.services.question_import_s2 import CombinedModelOutput, ModelOutput, ModelQuestion, ModelSourceAnswer
    calls = {"extraction": 0, "answer_extraction": 0, "matching": 0}
    question_title, answer_title = uuid4().hex, uuid4().hex

    class CombinedProvider:
        def extract(self, _pdf, **kwargs):
            assert bool(kwargs.get("include_answers")) == (mode == "combined")
            assert PdfReader(BytesIO(_pdf)).pages[0]["/MathImportTestSource"] == question_title
            calls["extraction"] += 1
            values = dict(complete=True, questions=[ModelQuestion(
                original_number=str(index), question_text=f"计算 {index} + {index} 的结果：____。",
                page_start=1, page_end=1, figure_status="no_figure") for index in (1, 2)])
            if mode == "combined":
                values["source_answers"] = [ModelSourceAnswer(original_number=number, answer_text="2",
                    page_start=1, page_end=1) for number in answer_numbers]
            output = (CombinedModelOutput if mode == "combined" else ModelOutput)(**values)
            return output, {
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                    "response_id": "offline-combined", "elapsed_seconds": 0.1}, 0.1

    class SeparateProvider:
        def extract(self, _pdf, **kwargs):
            assert PdfReader(BytesIO(_pdf)).pages[0]["/MathImportTestSource"] == answer_title
            calls["answer_extraction"] += 1
            return separate.validate_answer_output({"complete": True, "source_answers": [
                {"original_number": number, "answer_text": "2", "page_start": 1, "page_end": 1}
                for number in answer_numbers]}, kwargs["page_count"]), {
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                    "response_id": f"offline-separate-{calls['answer_extraction']}", "elapsed_seconds": 0.1}

    class MatchProvider:
        def review(self, context, **_kwargs):
            calls["matching"] += 1
            question = context["questions"][0]
            return [{"answer_id": answer["answer_id"],
                     "candidate_item_id": None if uncertain_match else question["item_id"],
                     "evidence_quote": "" if uncertain_match else question["stem"],
                     "reason": "无法确定" if uncertain_match else "题干一致"}
                    for answer in context["answers"]], {
                        "estimated_cny": 0.002, "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                        "response_id": "offline-matching"}

    monkeypatch.setattr(extraction, "QwenPdfProvider", CombinedProvider)
    monkeypatch.setattr(separate, "QwenSeparateAnswerProvider", SeparateProvider)
    monkeypatch.setattr(matching, "QwenAnswerMatchProvider", MatchProvider)
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.pages[0][NameObject("/MathImportTestSource")] = TextStringObject(question_title)
    writer.add_metadata({"/Title": question_title})
    pdf = BytesIO()
    writer.write(pdf)
    files = [("questions", "questions.pdf", pdf.getvalue())]
    if mode == "separate":
        writer.add_metadata({"/Title": answer_title})
        writer.pages[0][NameObject("/MathImportTestSource")] = TextStringObject(answer_title)
        for _ in range(1, answer_pages):
            page = writer.add_blank_page(width=612, height=792)
            page[NameObject("/MathImportTestSource")] = TextStringObject(answer_title)
        answer_pdf = BytesIO()
        writer.write(answer_pdf)
        files.append(("answers", "answers.pdf", answer_pdf.getvalue()))
    batch = create_batch(db, source_mode=mode, files=files)
    return batch, calls


@pytest.mark.parametrize("answer_numbers,generated_count", [(("1", "2"), 0), (("1",), 1), ((), 2)])
def test_source_extracts_answers_once_and_only_generates_missing(db, configured, monkeypatch, source_mode,
                                                              answer_numbers, generated_count):
    batch, calls = _source_upload(db, monkeypatch, answer_numbers=answer_numbers, mode=source_mode)
    _start(db, batch)
    _drain(db, batch)
    assert calls == {"extraction": 1, "answer_extraction": int(source_mode == "separate"), "matching": 0}
    assert len(configured) == generated_count
    if source_mode == "combined":
        assert "separate_answers" not in batch.checkpoint["s3"]
    else:
        assert costs(batch)["answer_extraction"] > 0
        assert batch.checkpoint["s3"]["separate_answers"]["calls"] == 1
    assert batch.checkpoint["automation"]["total_steps"] == (10 if source_mode == "separate" else 9)
    assert len(batch.checkpoint["automation"]["steps"]) == batch.checkpoint["automation"]["total_steps"]
    view = final_review(db, batch.id, refresh=True)
    for row in view["items"]:
        if str(row["ordinal"]) in answer_numbers:
            assert row["payload"]["answers"][0]["answer_source"] == "source_extracted"
            assert row["payload"]["answers"][0]["teacher_confirmed"] is False
            if source_mode == "separate":
                assert row["payload"]["answers"][0]["evidence"][0]["file_id"] == batch.files[1]["file_id"]
    assert db.scalar(select(func.count()).select_from(QuestionImportAuditEvent).where(
        QuestionImportAuditEvent.batch_id == batch.id, QuestionImportAuditEvent.decision == "approved")) == 0
    request = _request(view, route="direct_pool")
    db.commit()
    assert confirm_final_import(db, batch.id, request, actor="teacher-combined")["count"] == 2
    assert confirm_final_import(db, batch.id, request, actor="teacher-combined")["replayed"]


def test_source_automatically_matches_before_generating_answers(db, configured, monkeypatch, source_mode):
    batch, calls = _source_upload(db, monkeypatch, answer_numbers=("9",), mode=source_mode)
    _start(db, batch)
    for _ in range(10):
        process_automation_one()
        validation.process_file_validation_one()
        extraction.process_s2_one()
        dedupe.process_global_dedupe_one()
        separate.process_separate_answers_one()
        db.expire_all()
        if batch.checkpoint.get("s3", {}).get("source_answer_reconciliation"):
            break
    assert not matching.process_answer_matching_one()  # No autonomous legacy dispatch before stage budget allocation.
    _drain(db, batch)
    assert calls == {"extraction": 1, "answer_extraction": int(source_mode == "separate"), "matching": 1}
    assert len(configured) == 1
    assert costs(batch)["answer_matching"] == 0.002
    from app.services.question_import_control import call_counts
    assert call_counts(batch)["answer_matching"] == 1
    items = list(db.scalars(select(QuestionImportItem).where(QuestionImportItem.batch_id == batch.id).order_by(QuestionImportItem.ordinal)))
    assert items[0].payload["answers"][0]["match_method"] == "model_assisted"
    assert items[1].payload["answers"][0]["answer_source"] == "model_generated"


@pytest.mark.parametrize("route", ["library_only", "direct_pool"])
def test_source_uncertain_matching_continues_to_final_and_can_claim_source(db, configured, monkeypatch, route, source_mode):
    batch, calls = _source_upload(db, monkeypatch, answer_numbers=("9",), uncertain_match=True, mode=source_mode)
    _start(db, batch)
    _drain(db, batch)
    assert calls["matching"] == 1 and len(configured) == 2
    view = final_review(db, batch.id, refresh=True)
    issue = next(row for row in view["issues"] if row["kind"] == "answer")
    assert issue["source_answer"]["text"] == "2"
    request = _request(view, route=route)
    request.items[0].source_answer_issue_key = issue["key"]
    request.items[0].answer_text = "2"
    db.commit()
    result = confirm_final_import(db, batch.id, request, actor="teacher-combined")
    assert result["count"] == 2
    item = db.get(QuestionImportItem, request.items[0].item_id)
    selected = next(row for row in item.payload["answers"] if row["answer_id"] == item.payload["selected_answer_id"])
    assert selected["answer_source"] == "source_extracted"
    assert any(row["answer_source"] == "model_generated" for row in item.payload["answers"])
    assert confirm_final_import(db, batch.id, request, actor="teacher-combined")["replayed"]


def test_source_matching_pause_resume_does_not_duplicate_call(db, configured, monkeypatch, source_mode):
    batch, calls = _source_upload(db, monkeypatch, answer_numbers=("9",), mode=source_mode)
    _start(db, batch)
    for _ in range(20):
        process_automation_one()
        validation.process_file_validation_one()
        extraction.process_s2_one()
        dedupe.process_global_dedupe_one()
        separate.process_separate_answers_one()
        db.expire_all()
        if (batch.checkpoint.get("s3", {}).get("answer_model_matching") or {}).get("status") == "queued":
            break
    pause_automation(db, batch.id)
    db.commit()
    assert not matching.process_answer_matching_one()
    _start(db, batch, resume=True)
    _drain(db, batch)
    assert calls["extraction"] == calls["matching"] == 1


def test_source_final_can_select_existing_source_answer_without_replacing_versions(db, configured, monkeypatch, source_mode):
    batch, _ = _source_upload(db, monkeypatch, mode=source_mode)
    _start(db, batch)
    _drain(db, batch)
    item = db.scalar(select(QuestionImportItem).where(QuestionImportItem.batch_id == batch.id).order_by(QuestionImportItem.ordinal))
    original = item.payload["answers"][0]
    item.payload = {**item.payload, "answers": [original, {"answer_id": "alternative", "text": "9",
                    "answer_source": "teacher_entered", "teacher_confirmed": False}], "selected_answer_id": "alternative"}
    view = final_review(db, batch.id, refresh=True)
    request = _request(view)
    request.items[0].selected_answer_id = original["answer_id"]
    request.items[0].answer_text = original["text"]
    db.commit()
    assert confirm_final_import(db, batch.id, request, actor="teacher-combined")["count"] == 2
    assert item.payload["selected_answer_id"] == original["answer_id"]
    assert len(item.payload["answers"]) == 2


def test_source_invalid_source_claim_rolls_back_entire_final_set(db, configured, monkeypatch, source_mode):
    batch, _ = _source_upload(db, monkeypatch, answer_numbers=("9",), uncertain_match=True, mode=source_mode)
    _start(db, batch)
    _drain(db, batch)
    view = final_review(db, batch.id, refresh=True)
    request = _request(view)
    request.items[0].answer_text = "edited in the final workbench"
    request.items[1].source_answer_issue_key = "missing-source-issue"
    db.commit()
    with pytest.raises(ImportProblem, match="资料答案"):
        confirm_final_import(db, batch.id, request, actor="teacher-combined")
    assert db.scalar(select(func.count()).select_from(Question).where(Question.import_batch_id == batch.id)) == 0
    first = db.get(QuestionImportItem, request.items[0].item_id)
    assert all(answer["text"] != "edited in the final workbench" for answer in first.payload["answers"])


def test_source_matching_unknown_cost_pauses_and_explicit_resume_keeps_extraction(db, configured, monkeypatch, source_mode):
    batch, calls = _source_upload(db, monkeypatch, answer_numbers=("9",), mode=source_mode)
    original_provider = matching.QwenAnswerMatchProvider

    class UnknownUsageProvider:
        def review(self, context, **_kwargs):
            return [], {"estimated_cny": None, "usage": {}}

    monkeypatch.setattr(matching, "QwenAnswerMatchProvider", UnknownUsageProvider)
    _start(db, batch)
    for _ in range(25):
        for worker in (process_automation_one, validation.process_file_validation_one, extraction.process_s2_one,
                       dedupe.process_global_dedupe_one, separate.process_separate_answers_one, matching.process_answer_matching_one):
            worker()
        db.expire_all()
        if batch.checkpoint["automation"]["status"] == "paused":
            break
    assert batch.checkpoint["automation"]["step"] == "answer_matching"
    assert batch.checkpoint["automation"]["status"] == "paused"
    assert batch.checkpoint["automation"]["unknown_reserved_cny"] > 0
    assert configured == []
    monkeypatch.setattr(matching, "QwenAnswerMatchProvider", original_provider)
    _start(db, batch, resume=True)
    _drain(db, batch)
    assert calls["extraction"] == calls["matching"] == 1
    assert batch.checkpoint["s3"]["answer_model_matching"]["calls"] == 2


def test_source_matching_enforces_aggregate_call_limit_before_provider(db, configured, monkeypatch, source_mode):
    batch, calls = _source_upload(db, monkeypatch, answer_numbers=("9",), mode=source_mode)
    _start(db, batch)
    for _ in range(20):
        for worker in (process_automation_one, validation.process_file_validation_one, extraction.process_s2_one,
                       dedupe.process_global_dedupe_one, separate.process_separate_answers_one):
            worker()
        db.expire_all()
        if (batch.checkpoint.get("s3", {}).get("answer_model_matching") or {}).get("status") == "queued":
            break
    checkpoint = {**batch.checkpoint}
    stages = {**checkpoint["s3"]}
    stages["answer_model_matching"] = {**stages["answer_model_matching"], "call_limit": 0}
    batch.checkpoint = {**checkpoint, "s3": stages}
    db.commit()
    assert matching.process_answer_matching_one()
    db.expire_all()
    assert batch.checkpoint["s3"]["answer_model_matching"]["error_code"] == "AUTOMATION_CALL_LIMIT"
    assert calls["matching"] == 0


def test_source_conflicting_source_answers_stay_for_final_selection(db, configured, monkeypatch, source_mode):
    batch, _ = _source_upload(db, monkeypatch, answer_numbers=("1", "1"), uncertain_match=True, mode=source_mode)
    original_provider = extraction.QwenPdfProvider if source_mode == "combined" else separate.QwenSeparateAnswerProvider

    class ConflictProvider(original_provider):
        def extract(self, *args, **kwargs):
            result = super().extract(*args, **kwargs)
            output = result[0]
            output.source_answers[1].answer_text = "3"
            return result

    monkeypatch.setattr(extraction if source_mode == "combined" else separate,
                        "QwenPdfProvider" if source_mode == "combined" else "QwenSeparateAnswerProvider", ConflictProvider)
    _start(db, batch)
    _drain(db, batch)
    assert len(configured) == 2
    view = final_review(db, batch.id, refresh=True)
    pending = [issue for issue in view["issues"] if issue["kind"] == "answer"]
    assert {issue["source_answer"]["text"] for issue in pending} == {"2", "3"}
    request = _request(view)
    request.items[0].source_answer_issue_key = next(issue["key"] for issue in pending if issue["source_answer"]["text"] == "3")
    request.items[0].answer_text = "3"
    db.commit()
    assert confirm_final_import(db, batch.id, request, actor="teacher-combined")["count"] == 2


def test_source_all_catalog_duplicates_can_finish_without_paid_followups(db, configured, monkeypatch, source_mode):
    first, _ = _source_upload(db, monkeypatch, mode=source_mode)
    _start(db, first)
    _drain(db, first)
    view = final_review(db, first.id, refresh=True)
    request = _request(view)
    db.commit()
    assert confirm_final_import(db, first.id, request, actor="teacher-combined")["count"] == 2
    configured.clear()
    batch, calls = _source_upload(db, monkeypatch, mode=source_mode)
    _start(db, batch)
    _drain(db, batch)
    assert calls["matching"] == 0 and configured == []
    assert batch.checkpoint["automation"]["steps"]["labels"] == "skipped"
    view = final_review(db, batch.id, refresh=True)
    assert all(row["payload"].get("teacher_decision") == "skipped_duplicate" for row in view["items"])
    request = FinalImportRequest(operation_id=uuid4(), snapshot=view["snapshot"], items=[])
    db.commit()
    assert confirm_final_import(db, batch.id, request, actor="teacher-combined")["count"] == 0


def _until_separate_queued(db, batch):
    for _ in range(20):
        for worker in (process_automation_one, validation.process_file_validation_one,
                       extraction.process_s2_one, dedupe.process_global_dedupe_one):
            worker()
        db.expire_all()
        state = batch.checkpoint.get("s3", {}).get("separate_answers") or {}
        if state.get("status") == "queued":
            assert batch.checkpoint["automation"]["step"] == "answer_extraction"
            assert "call_limit" in state
            assert "answer_model_matching" not in batch.checkpoint["s3"]
            return
    pytest.fail(f"Separate extraction was not dispatched: {batch.checkpoint}")


def test_separate_pause_queued_extraction_resumes_without_reextracting_questions(db, configured, monkeypatch):
    batch, calls = _source_upload(db, monkeypatch, mode="separate")
    _start(db, batch)
    _until_separate_queued(db, batch)
    assert calls["answer_extraction"] == 0
    pause_automation(db, batch.id)
    db.commit()
    assert not separate.process_separate_answers_one()
    _start(db, batch, resume=True)
    _drain(db, batch)
    assert calls == {"extraction": 1, "answer_extraction": 1, "matching": 0}


def test_separate_completed_unknown_usage_resumes_without_reextracting_answer_file(db, configured, monkeypatch):
    batch, calls = _source_upload(db, monkeypatch, mode="separate")
    original = separate.QwenSeparateAnswerProvider

    class UnknownUsageProvider(original):
        def extract(self, *args, **kwargs):
            output, meta = super().extract(*args, **kwargs)
            return output, {**meta, "usage": {}}

    monkeypatch.setattr(separate, "QwenSeparateAnswerProvider", UnknownUsageProvider)
    _start(db, batch)
    _until_separate_queued(db, batch)
    separate.process_separate_answers_one()
    process_automation_one()
    db.expire_all()
    assert batch.checkpoint["automation"]["status"] == "paused"
    assert batch.checkpoint["s3"]["separate_answers"]["status"] == "completed"
    reserve = batch.checkpoint["automation"]["unknown_reserved_cny"]
    assert reserve > 0 and configured == []
    _start(db, batch, resume=True)
    _drain(db, batch)
    assert calls["extraction"] == calls["answer_extraction"] == 1
    assert batch.checkpoint["automation"]["unknown_reserved_cny"] == reserve
    assert batch.checkpoint["s3"]["separate_answers"]["unknown_cost_retries"]


@pytest.mark.parametrize("code", ["MODEL_RESPONSE_TIMEOUT", "MODEL_CONNECT_TIMEOUT"])
def test_separate_extraction_timeout_keeps_question_results_and_retries_appropriately(db, configured, monkeypatch, code):
    batch, calls = _source_upload(db, monkeypatch, mode="separate")
    original = separate.QwenSeparateAnswerProvider
    failures = []

    class TimeoutProvider:
        def extract(self, *_args, **_kwargs):
            failures.append(1)
            raise ImportProblem(code, "offline request timeout")

    monkeypatch.setattr(separate, "QwenSeparateAnswerProvider", TimeoutProvider)
    _start(db, batch)
    _until_separate_queued(db, batch)
    separate.process_separate_answers_one()
    process_automation_one()
    db.expire_all()
    assert configured == [] and calls["extraction"] == 1
    if code == "MODEL_RESPONSE_TIMEOUT":
        assert batch.checkpoint["automation"]["status"] == "paused"
        assert batch.checkpoint["s3"]["separate_answers"]["calls"] == 1
        assert batch.checkpoint["automation"]["unknown_reserved_cny"] > 0
        assert not separate.process_separate_answers_one()
        _start(db, batch, resume=True)
    else:
        assert batch.checkpoint["automation"]["status"] == "running"
        assert batch.checkpoint["automation"]["retry_requested"]
        batch.checkpoint = {**batch.checkpoint, "automation": {**batch.checkpoint["automation"],
            "retry_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}}
        db.commit()
    monkeypatch.setattr(separate, "QwenSeparateAnswerProvider", original)
    _drain(db, batch)
    assert failures == [1]
    assert calls["extraction"] == calls["answer_extraction"] == 1


def test_separate_total_call_limit_pauses_before_answer_file_dispatch(db, configured, monkeypatch):
    monkeypatch.setattr(get_settings(), "question_import_s2_max_calls", 2)
    batch, calls = _source_upload(db, monkeypatch, mode="separate")
    _start(db, batch)
    for _ in range(15):
        for worker in (process_automation_one, validation.process_file_validation_one,
                       extraction.process_s2_one, dedupe.process_global_dedupe_one,
                       separate.process_separate_answers_one):
            worker()
        db.expire_all()
        if batch.checkpoint["automation"]["status"] == "paused":
            break
    assert batch.checkpoint["automation"]["step"] == "answer_extraction"
    assert batch.checkpoint["automation"]["error_code"] == "AUTOMATION_CALL_LIMIT"
    assert calls["answer_extraction"] == 0


def test_separate_parallel_extraction_respects_remaining_total_call_allowance(db, configured, monkeypatch):
    from app.services.question_import_s2 import PageUnit
    monkeypatch.setattr(get_settings(), "question_import_s2_parallel_units", 4)
    monkeypatch.setattr(separate, "plan_answer_units", lambda *_args, **_kwargs: [
        {**PageUnit(index=page - 1, first_page=page, last_page=page,
                    core_first_page=page, core_last_page=page).__dict__, "status": "pending"}
        for page in range(1, 4)])
    batch, calls = _source_upload(db, monkeypatch, mode="separate", answer_pages=3)
    _start(db, batch)
    _until_separate_queued(db, batch)
    s3 = {**batch.checkpoint["s3"]}
    s3["separate_answers"] = {**s3["separate_answers"], "call_limit": 1}
    batch.checkpoint = {**batch.checkpoint, "s3": s3}
    db.commit()
    assert separate.process_separate_answers_one()
    assert separate.process_separate_answers_one()
    process_automation_one()
    db.expire_all()
    assert calls["answer_extraction"] == 1
    assert batch.checkpoint["s3"]["separate_answers"]["calls"] == 1
    assert batch.checkpoint["automation"]["error_code"] == "AUTOMATION_CALL_LIMIT"


def test_separate_cached_response_can_finish_at_call_limit_without_another_call(db, configured, monkeypatch):
    batch, calls = _source_upload(db, monkeypatch, mode="separate")
    _start(db, batch)
    _until_separate_queued(db, batch)
    separate.process_separate_answers_one()
    db.expire_all()
    from copy import deepcopy
    s3 = deepcopy(batch.checkpoint["s3"])
    task = s3["separate_answers"]
    task.update(status="queued", call_limit=1)
    task["units"][0]["status"] = "pending"  # Simulate recovery after saving/accounting the response.
    batch.checkpoint = {**batch.checkpoint, "s3": s3}
    db.commit()
    _drain(db, batch)
    assert calls["answer_extraction"] == 1
    assert batch.checkpoint["s3"]["separate_answers"]["calls"] == 1


def test_separate_manual_inflight_extraction_cannot_be_adopted_by_automation(db, configured, monkeypatch):
    batch, _ = _source_upload(db, monkeypatch, mode="separate")
    batch.status, batch.stage = "review_pending", "s2_completed"
    batch.checkpoint = {"s3": {"separate_answers": {"status": "processing"}}}
    db.commit()
    with pytest.raises(ImportProblem) as error:
        _start(db, batch)
    assert error.value.code == "COMMIT_CONFLICT"
