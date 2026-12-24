from __future__ import annotations

import json
import shutil
import uuid
import zipfile
from io import BytesIO
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pymupdf as fitz
import pytest
from pypdf import PdfWriter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import engine
from app.models import QuestionImportItem
from app.services.question_import import DOCX_CONVERSION_VERSION, ImportProblem, _path_for, create_batch, retry_batch
from app.services.question_import_s2 import (
    COMBINED_PROMPT_VERSION, LEGACY_COMBINED_PROMPT_VERSION,
    PROMPT_VERSION, LEGACY_PROMPT_VERSION,
    QwenPdfProvider, candidate_from_question, candidate_key, estimate_cost,
    overlap_candidate_is_duplicate, resolved_overlap_option, resolved_overlap_subquestions,
    decode_qwen_response, parse_model_output, plan_units, prepare_pdf,
)
from app.services.question_import_s2_worker import claim_s2, reconcile_completed_unit_costs, skip_incomplete_s2_page, start_s2
from app.services.question_import_s3_review import list_review_issues
from app.services.question_import_s3_images import list_images
import app.services.question_import_s2_worker as s2_worker
import app.services.question_import_s2 as s2_service


def test_combined_page_roles_tolerates_unreadable_text_layer(monkeypatch):
    class BrokenPage:
        def extract_text(self):
            raise ValueError("bad font map")

    class TextPage:
        def extract_text(self):
            return "参考答案\n1. B"

    monkeypatch.setattr(s2_service, "PdfReader", lambda *_args, **_kwargs:
                        SimpleNamespace(pages=[BrokenPage(), TextPage()]))
    assert s2_service.pdf_page_roles(b"pdf") == ["mixed", "answer"]


def test_source_answer_signal_is_advisory_and_page_checked():
    unit = plan_units(2, pages_per_unit=2, overlap=0)[0]
    output = parse_model_output({"complete": True, "questions": [],
        "unresolved_fragments": [], "source_answer_signals": [
            {"page": 2, "evidence": "原文有参考答案标题及结果"}]}, unit)
    assert output.source_answer_signals[0].page == 2
    with pytest.raises(ImportProblem) as error:
        parse_model_output({"complete": True, "questions": [],
            "unresolved_fragments": [], "source_answer_signals": [
                {"page": 3, "evidence": "超出页段"}]}, unit)
    assert error.value.code == "INVALID_MODEL_PAGE"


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


def _pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def _model_question(page: int = 1) -> dict:
    return {
        "original_number": "3", "question_text": "计算 1+2", "options": [],
        "subquestions": ["（1）求和"], "math_fragments": ["1+2"],
        "diagram_clues": [], "page_start": page, "page_end": page,
        "uncertain_fragments": [],
    }


def _docx() -> bytes:
    output = BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("[Content_Types].xml", """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""")
        archive.writestr("_rels/.rels", """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>""")
        archive.writestr("word/document.xml", """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:body><w:p><w:r><w:t>Test question 1 + 2 = ?</w:t></w:r></w:p></w:body>
</w:document>""")
    return output.getvalue()


def _docx_with_math() -> bytes:
    """An inline Word OMML fraction, matching the formula type lost in the sample."""
    document = """<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">
<w:body><w:p><w:r><w:t>Reciprocal of </w:t></w:r>
<m:oMath><m:r><m:t>-</m:t></m:r><m:f>
<m:num><m:r><m:t>1</m:t></m:r></m:num>
<m:den><m:r><m:t>2</m:t></m:r></m:den>
</m:f></m:oMath><w:r><w:t> is sought.</w:t></w:r></w:p></w:body>
</w:document>"""
    output = BytesIO()
    with zipfile.ZipFile(BytesIO(_docx())) as source, zipfile.ZipFile(output, "w") as target:
        for name in source.namelist():
            target.writestr(name, document if name == "word/document.xml" else source.read(name))
    return output.getvalue()


def _docx_with_nested_math() -> bytes:
    """Word-style OMML inside a run: LibreOffice used to omit it silently."""
    output = BytesIO()
    with zipfile.ZipFile(BytesIO(_docx_with_math())) as source, zipfile.ZipFile(output, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "word/document.xml":
                data = data.replace(b"<m:oMath>", b"<w:r><w:rPr><w:rFonts w:ascii='Cambria Math'/></w:rPr><m:oMath>")
                data = data.replace(b"</m:oMath>", b"</m:oMath></w:r>")
            target.writestr(name, data)
    return output.getvalue()


def test_page_overlap_mapping_and_model_guard():
    units = plan_units(5, pages_per_unit=2, overlap=1)
    assert [(unit.first_page, unit.last_page) for unit in units] == [(1, 3), (3, 5)]
    assert sum(unit.page_count for unit in units) == 6
    assert sum(unit.page_count for unit in plan_units(50, pages_per_unit=2, overlap=1)) == 74
    assert [(unit.first_page, unit.last_page) for unit in plan_units(2, pages_per_unit=2, overlap=1)] == [(1, 2)]
    assert [(unit.first_page, unit.last_page) for unit in plan_units(17, pages_per_unit=2, overlap=1)][-1] == (15, 17)
    assert len(plan_units(17, pages_per_unit=2, overlap=1)) == 8
    final_units = plan_units(29, pages_per_unit=4, overlap=1)
    assert len(final_units) == 7
    assert (final_units[-1].first_page, final_units[-1].last_page,
            final_units[-1].core_last_page) == (25, 29, 29)
    question = _model_question(page=2)
    output = parse_model_output({"complete": True, "questions": [question],
                                 "unresolved_fragments": []}, units[1])
    candidate = candidate_from_question(str(uuid4()), output.questions[0], units[1])
    assert candidate["source"]["page_start"] == 4
    assert candidate["content"]["question_text"].endswith("（1）求和")
    assert candidate["tags"]["is_required"] is False
    assert candidate["teacher_decision"] == "pending"
    assert candidate_key(candidate) == candidate_key(candidate)
    structured = {**question, "subquestions": [{"key": "①", "text": "判断正误"}]}
    structured_output = parse_model_output({"complete": True, "questions": [structured],
                                            "unresolved_fragments": []}, units[1])
    structured_candidate = candidate_from_question(str(uuid4()), structured_output.questions[0], units[1])
    assert structured_candidate["content"]["question_text"].endswith("①判断正误")
    assert structured_candidate["extraction"]["subquestions"] == ["①判断正误"]
    numbered = {**question, "subquestions": [{"number": "(1)", "text": "判断正误"}]}
    numbered_output = parse_model_output({"complete": True, "questions": [numbered],
                                          "unresolved_fragments": []}, units[1])
    numbered_candidate = candidate_from_question(str(uuid4()), numbered_output.questions[0], units[1])
    assert numbered_candidate["extraction"]["subquestions"] == ["(1)判断正误"]
    labeled = {**question, "subquestions": [{"label": "①", "text": "判断正误"}]}
    labeled_output = parse_model_output({"complete": True, "questions": [labeled],
                                         "unresolved_fragments": []}, units[1])
    labeled_candidate = candidate_from_question(str(uuid4()), labeled_output.questions[0], units[1])
    assert labeled_candidate["extraction"]["subquestions"] == ["①判断正误"]
    reused_names = {**question, "subquestions": [{"original_number": "(1)", "question_text": "判断正误"}]}
    reused_output = parse_model_output({"complete": True, "questions": [reused_names],
                                        "unresolved_fragments": []}, units[1])
    reused_candidate = candidate_from_question(str(uuid4()), reused_output.questions[0], units[1])
    assert reused_candidate["extraction"]["subquestions"] == ["(1)判断正误"]
    assert reused_candidate["content"]["question_text"].endswith("(1)判断正误")
    with pytest.raises(ImportProblem, match=r"questions\[0\]\.subquestions\[0\]"):
        parse_model_output({"complete": True, "questions": [{**question, "subquestions": [
            {"original_number": "(1)", "question_text": "判断正误", "extra": "unexpected"}]}],
                            "unresolved_fragments": []}, units[1])
    with pytest.raises(ImportProblem, match="页码"):
        parse_model_output({"complete": True, "questions": [_model_question(page=5)],
                            "unresolved_fragments": []}, units[0])
    with pytest.raises(ImportProblem, match="不完整"):
        parse_model_output({"complete": False, "questions": [],
                            "unresolved_fragments": []}, units[0])
    with pytest.raises(ImportProblem, match="字段"):
        parse_model_output({"complete": True, "questions": [{**question, "is_required": True}],
                            "unresolved_fragments": []}, units[0])


def test_overlap_reconciliation_keeps_distinct_math_and_resolves_attached_option():
    file_id = str(uuid4())
    first_unit, second_unit = plan_units(4, pages_per_unit=2, overlap=1)
    first = candidate_from_question(file_id, parse_model_output({
        "complete": True, "questions": [{
            **_model_question(page=2), "page_end": 3,
            "question_text": "计算 1/2 + 3/4",
            "options": [{"key": "C", "text": "甲错误，乙正确"}],
        }], "unresolved_fragments": [],
    }, first_unit).questions[0], first_unit)
    second = candidate_from_question(file_id, parse_model_output({
        "complete": True, "questions": [{
            **_model_question(page=1), "question_text": "计算 \\frac{1}{2}+\\frac{3}{4}。",
            "options": [{"key": "C", "text": "甲错误，乙正确"}],
        }], "unresolved_fragments": [],
    }, second_unit).questions[0], second_unit)
    assert overlap_candidate_is_duplicate(first, second, boundary_page=3)
    changed_number = json.loads(json.dumps(second))
    changed_number["content"]["question_text"] = "计算 1/2 + 5/4"
    assert not overlap_candidate_is_duplicate(first, changed_number, boundary_page=3)
    changed_option = json.loads(json.dumps(second))
    changed_option["content"]["options"][0]["text"] = "甲乙均正确"
    assert not overlap_candidate_is_duplicate(first, changed_option, boundary_page=3)
    missing_options = json.loads(json.dumps(second))
    missing_options["content"]["options"] = []
    assert not overlap_candidate_is_duplicate(first, missing_options, boundary_page=3)
    assert resolved_overlap_option({"page": 3, "text": "C. 甲错误，乙正确"},
                                   boundary_page=3, previous=[first])
    assert not resolved_overlap_option({"page": 3, "text": "D. 甲、乙均错误"},
                                       boundary_page=3, previous=[first])
    assert not resolved_overlap_option({"page": 4, "text": "C. 甲错误，乙正确"},
                                       boundary_page=3, previous=[first])


def test_overlap_same_page_number_matches_formula_notation_variants():
    source = {"file_id": str(uuid4()), "original_number": "9", "page_start": 5}
    first = {"source": source, "content": {"question_text": "当 -a = -7 时， -a 的相反数是（ ）",
             "options": [{"key": "A", "text": "7"}, {"key": "C", "text": "±7"}]}}
    second = json.loads(json.dumps(first))
    second["content"]["options"][1]["text"] = "$\\pm 7$"
    assert overlap_candidate_is_duplicate(first, second, boundary_page=5)
    different_math = json.loads(json.dumps(second))
    different_math["content"]["question_text"] = "当 -a = -8 时， -a 的相反数是（ ）"
    assert not overlap_candidate_is_duplicate(first, different_math, boundary_page=5)

    first["source"]["original_number"] = "10"
    first["content"]["question_text"] = "化简 -(-(-...(-1)...)))（上方标注“2022 个负号”）的结果的相反数为（ ）"
    first["content"]["options"] = [{"key": "A", "text": "-1"}, {"key": "B", "text": "1"}]
    second = json.loads(json.dumps(first))
    second["content"]["question_text"] = (
        "化简 \\(\\frac{2022 \\text{个负号}}{-(-(-\\cdots(-1)\\cdots)))}\\) 的结果的相反数为（）")
    assert overlap_candidate_is_duplicate(first, second, boundary_page=5)
    second["content"]["options"][1]["text"] = "2"
    assert not overlap_candidate_is_duplicate(first, second, boundary_page=5)


def test_same_unit_partial_question_keeps_both_candidates_for_review():
    from scripts.reconcile_s2_overlap import audit

    source = {"file_id": str(uuid4()), "original_number": "8", "page_start": 13}
    partial = {"source": source, "content": {"question_text": "计算：(1) (-12)-(-15);", "options": []},
               "teacher_decision": "pending"}
    complete = json.loads(json.dumps(partial))
    complete["content"]["question_text"] = "计算：(1) $(-12)-(-15)$; (2) $0-2020$; (3) $(-7.5)-5.6$."
    assert overlap_candidate_is_duplicate(partial, complete, boundary_page=13)
    items = [SimpleNamespace(id=uuid4(), ordinal=index, revision=1, payload=payload)
             for index, payload in enumerate((partial, complete), start=1)]
    batch = SimpleNamespace(stage="s2_completed", status="review_pending", checkpoint={"s2": {
        "units": [{"first_page": 13, "candidate_count": 2, "unresolved_fragments": []}]}})
    suspects, unresolved = audit(batch, items)
    assert unresolved == []
    assert suspects[0]["other_item_id"] == str(items[0].id)
    assert suspects[0]["candidate_item_id"] == str(items[1].id)
    assert [item.ordinal for item in items] == [1, 2]


def test_empty_array_response_reports_actual_failure():
    body = {"choices": [{"finish_reason": "stop", "message": {"content": "[]"}}]}
    with pytest.raises(ImportProblem, match="空数组") as error:
        decode_qwen_response(body, page_count=3, elapsed=1.0, model="qwen3.8-flash")
    assert error.value.code == "INVALID_MODEL_OUTPUT"


def test_failed_alias_response_can_be_reused_without_another_model_call(tmp_path, monkeypatch):
    artifact = tmp_path / "saved.json"
    question = {**_model_question(), "subquestions": [
        {"original_number": "(1)", "question_text": "求和"}]}
    body = {"id": "already-paid", "choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps({"complete": True, "questions": [question],
                               "unresolved_fragments": []})}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                  "x_tools": {"pdf_page_parser": {"count": 1}}}}
    artifact.write_text(json.dumps({"raw_response": body, "elapsed_seconds": 1.0}), encoding="utf-8")
    monkeypatch.setattr(s2_worker, "_result_path", lambda *_: artifact)
    monkeypatch.setattr(s2_worker, "QwenPdfProvider", lambda: pytest.fail("unexpected paid model call"))
    unit = plan_units(1, pages_per_unit=1, overlap=0)[0]
    output, meta = s2_worker._extract_unit(uuid4(), str(uuid4()), None, unit, retry_invalid=True)
    assert output.questions[0].subquestions[0].original_number == "(1)"
    assert meta["response_id"] == "already-paid"


def test_incomplete_retry_splits_core_then_allows_single_page_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(s2_worker, "_result_path", lambda _batch, _file, index: tmp_path / f"{index}.json")
    checkpoint = {"page_count": 8, "prompt_version": s2_worker.PROMPT_VERSION,
                  "units": [
                      {"index": 0, "first_page": 1, "last_page": 5,
                       "core_first_page": 1, "core_last_page": 4, "status": "pending"},
                      {"index": 1, "first_page": 5, "last_page": 8,
                       "core_first_page": 5, "core_last_page": 8, "status": "pending"},
                  ], "failed_unit": {"index": 0, "code": "INCOMPLETE_MODEL_OUTPUT"}}
    assert s2_worker._adapt_incomplete_unit(checkpoint, uuid4(), str(uuid4()))
    assert [(u["index"], u["first_page"], u["core_last_page"], u["last_page"])
            for u in checkpoint["units"]] == [(0, 1, 2, 3), (1, 3, 4, 5), (2, 5, 8, 8)]
    assert not s2_worker._adapt_incomplete_unit(checkpoint, uuid4(), str(uuid4()))

    checkpoint["units"][0]["core_last_page"] = 1
    checkpoint["units"][0]["last_page"] = 4
    checkpoint["failed_unit"] = {"index": 0, "code": "INCOMPLETE_MODEL_OUTPUT"}
    assert s2_worker._adapt_incomplete_unit(checkpoint, uuid4(), str(uuid4()))
    assert checkpoint["units"][0]["last_page"] == 2
    assert checkpoint["recovery_history"][-1]["action"] == "trim_context"
    assert not s2_worker._adapt_incomplete_unit(checkpoint, uuid4(), str(uuid4()))
    checkpoint["failed_unit"] = {"index": 0, "code": "INCOMPLETE_MODEL_OUTPUT"}
    assert s2_worker._adapt_incomplete_unit(checkpoint, uuid4(), str(uuid4()))
    assert checkpoint["recovery_history"][-1]["action"] == "retry_single_page"
    assert checkpoint["units"][0]["last_page"] == 2


@pytest.mark.parametrize("code", ["MODEL_OUTPUT_TRUNCATED", "MODEL_INPUT_TOO_LARGE"])
def test_manual_retry_retries_single_page_when_no_more_context_can_be_removed(code):
    state = {"page_count": 1, "units": [{**plan_units(1, pages_per_unit=1, overlap=0)[0].__dict__,
                                          "status": "pending"}],
             "failed_unit": {"index": 0, "code": code}}
    assert s2_worker._adapt_incomplete_unit(state, uuid4(), str(uuid4()))
    assert state["recovery_history"][-1]["action"] == "retry_single_page"
    assert state["units"][0]["first_page"] == state["units"][0]["last_page"] == 1


@pytest.mark.parametrize("code,expected_pages", [
    ("MODEL_REQUEST_FAILED", [4]),
    ("MODEL_RESPONSE_TIMEOUT", [3, 2]),
    ("MODEL_CONNECT_TIMEOUT", [4]),
    ("MODEL_INPUT_TOO_LARGE", [2, 2]),
])
def test_s2_manual_retry_shrinks_recoverable_page_failures(code, expected_pages):
    state = {"page_count": 4, "units": [{**plan_units(4, pages_per_unit=4, overlap=0)[0].__dict__,
                                          "status": "pending"}],
             "failed_unit": {"index": 0, "code": code}}
    adapted = s2_worker._adapt_incomplete_unit(state, uuid4(), str(uuid4()))
    assert adapted == (len(expected_pages) == 2)
    assert [row["last_page"] - row["first_page"] + 1 for row in state["units"]] == expected_pages
    if code == "MODEL_RESPONSE_TIMEOUT":
        assert not s2_worker._adapt_incomplete_unit(state, uuid4(), str(uuid4()))
        assert [row["last_page"] - row["first_page"] + 1 for row in state["units"]] == [3, 2]


@pytest.mark.parametrize("failure,expected", [
    ("connect", "MODEL_CONNECT_TIMEOUT"),
    ("read", "MODEL_RESPONSE_TIMEOUT"),
    ("large", "MODEL_INPUT_TOO_LARGE"),
])
def test_s2_provider_classifies_request_failures(failure, expected):
    def respond(request: httpx.Request):
        if failure == "connect":
            raise httpx.ConnectTimeout("connect timed out", request=request)
        if failure == "read":
            raise httpx.ReadTimeout("response timed out", request=request)
        return httpx.Response(413)

    settings = Settings(question_import_s2_api_key="test-only",
                        question_import_s2_base_url="https://example.invalid/compatible-mode/v1")
    provider = QwenPdfProvider(settings=settings, transport=httpx.MockTransport(respond))
    with pytest.raises(ImportProblem) as error:
        provider.extract(_pdf(), page_count=1)
    assert error.value.code == expected


def test_s2_retry_keeps_prefetched_later_unit_artifact_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(s2_worker, "_result_path", lambda _batch, _file, slot: tmp_path / f"{slot}.json")
    (tmp_path / "1.json").write_text("{}", encoding="utf-8")
    state = {"page_count": 8, "units": [
        {"index": 0, "first_page": 1, "last_page": 5,
         "core_first_page": 1, "core_last_page": 4, "status": "pending"},
        {"index": 1, "first_page": 5, "last_page": 8,
         "core_first_page": 5, "core_last_page": 8, "status": "pending"}],
        "failed_unit": {"index": 0, "code": "INCOMPLETE_MODEL_OUTPUT"}}
    assert s2_worker._adapt_incomplete_unit(state, uuid4(), str(uuid4()))
    assert [row["artifact_slot"] for row in state["units"]][::2] == [0, 1]
    assert state["units"][1]["artifact_slot"] not in {0, 1}


def test_resolved_overlap_subquestions_requires_unambiguous_cross_page_coverage():
    fragment = "(2)利用上述方法比较\\(-\\frac{43}{126}\\)与\\(-\\frac{79}{243}\\)的大小."
    output = parse_model_output({"complete": False, "questions": [_model_question(page=2)],
                                 "unresolved_fragments": [{"page": 1, "text": fragment,
                                                           "reason": "缺少题号与题干"}]},
                                plan_units(3, pages_per_unit=3, overlap=0)[0],
                                allow_incomplete=True)
    previous = [{"source": {"file_id": "source", "page_start": 12, "page_end": 13,
                            "original_number": "9"},
                 "extraction": {"subquestions": ["(2)利用上述方法比较 -43/126 与 -79/243 的大小."]}}]
    resolved = resolved_overlap_subquestions(output, boundary_page=13,
                                             source_file_id="source", previous=previous)
    assert resolved == [{"page": 13, "text": fragment,
                         "reason": "已由前一页段的跨页题小问完整收录",
                         "previous_question_page": 12, "previous_question_number": "9"}]
    assert resolved_overlap_subquestions(output, boundary_page=14,
                                         source_file_id="source", previous=previous) is None
    assert resolved_overlap_subquestions(output, boundary_page=13,
                                         source_file_id="other", previous=previous) is None
    wrong = [{**previous[0], "extraction": {"subquestions": ["(2)比较另两个分数"]}}]
    assert resolved_overlap_subquestions(output, boundary_page=13,
                                         source_file_id="source", previous=wrong) is None

    # The two model calls may omit a harmless prose character while preserving the formula.
    slightly_different = [{**previous[0], "extraction": {"subquestions": [
        "(2)用上述方法比较 -43/126 与 -79/243 的大小."]}}]
    assert resolved_overlap_subquestions(output, boundary_page=13,
                                         source_file_id="source", previous=slightly_different) == resolved

    # A changed operand or operation must stay visible as an advisory fragment.
    changed_number = [{**previous[0], "extraction": {"subquestions": [
        "(2)用上述方法比较 -43/126 与 -79/244 的大小."]}}]
    assert resolved_overlap_subquestions(output, boundary_page=13,
                                         source_file_id="source", previous=changed_number) is None
    changed_operation = [{**previous[0], "extraction": {"subquestions": [
        "(2)利用上述方法比较 +43/126 与 -79/243 的大小."]}}]
    assert resolved_overlap_subquestions(output, boundary_page=13,
                                         source_file_id="source", previous=changed_operation) is None
    changed_word = [{**previous[0], "extraction": {"subquestions": [
        "(2)利用上述方法比较 -43/126 与 -79/243 的大于关系."]}}]
    assert resolved_overlap_subquestions(output, boundary_page=13,
                                         source_file_id="source", previous=changed_word) is None
    ambiguous = [previous[0], {**previous[0], "source": {**previous[0]["source"],
                  "original_number": "10"}}]
    assert resolved_overlap_subquestions(output, boundary_page=13,
                                         source_file_id="source", previous=ambiguous) is None


@pytest.mark.parametrize("batch_error_code", ["INCOMPLETE_MODEL_OUTPUT", "S2_REVIEW_REQUIRED"])
def test_teacher_can_skip_only_failed_single_core_page_and_keep_review_issue(
        db, tmp_path, monkeypatch, batch_error_code):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.status, batch.stage = "failed", "s2_failed"
    batch.error_code = batch_error_code
    batch.error_message = "第 2–3 页：模型报告页段提取不完整"
    batch.checkpoint = {"s2": {"source_file_id": batch.files[0]["file_id"], "page_count": 3,
        "units": [
            {"index": 0, "first_page": 1, "last_page": 2,
             "core_first_page": 1, "core_last_page": 1, "status": "completed"},
            {"index": 1, "first_page": 2, "last_page": 3,
             "core_first_page": 2, "core_last_page": 2, "status": "pending"},
            {"index": 2, "first_page": 3, "last_page": 3,
             "core_first_page": 3, "core_last_page": 3, "status": "pending"}],
        "failed_unit": {"index": 1, "code": "INCOMPLETE_MODEL_OUTPUT"}}}
    db.flush()
    with pytest.raises(ImportProblem) as wrong_page:
        skip_incomplete_s2_page(db, batch.id, page=3, operator_token="operator-test")
    assert wrong_page.value.code == "S2_SKIP_NOT_ALLOWED"
    with pytest.raises(ImportProblem) as missing_token:
        skip_incomplete_s2_page(db, batch.id, page=2)
    assert missing_token.value.code == "S2_OPERATOR_REQUIRED"
    result = skip_incomplete_s2_page(db, batch.id, page=2, operator_token="operator-test")
    assert (result.status, result.stage, result.error_code) == ("uploaded", "s2_queued", None)
    units = result.checkpoint["s2"]["units"]
    assert [unit["status"] for unit in units] == ["completed", "completed", "pending"]
    assert units[1]["skipped_by_teacher"] is True
    assert units[1]["skip_error_message"] == "第 2–3 页：模型报告页段提取不完整"
    assert "failed_unit" not in result.checkpoint["s2"]
    assert len(units) == 3
    issues = list_review_issues(db, batch.id)
    assert len(issues) == 1 and issues[0]["page_numbers"] == [2]
    assert issues[0]["kind"] == "skipped_page"
    assert "已由教师跳过" in issues[0]["fragment_text"]


def test_qwen_private_file_payload_and_cost():
    captured = {}
    saved = []

    def respond(request: httpx.Request):
        captured.update(json.loads(request.content))
        assert request.url.path.endswith("/chat/completions")
        assert request.headers["authorization"] == "Bearer test-only"
        return httpx.Response(200, json={
            "id": "response-1", "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"complete": True, "questions": [{**_model_question(),
                                       "region": [0.1, 0.2, 0.8, 0.9]}],
                                       "unresolved_fragments": []})}}],
            "usage": {"prompt_tokens": 10000, "completion_tokens": 3000,
                      "x_tools": {"pdf_page_parser": {"count": 1}}},
        })

    settings = Settings(question_import_s2_api_key="test-only",
                        question_import_s2_base_url="https://example.invalid/compatible-mode/v1",
                        question_import_s2_max_output_tokens=12345)
    provider = QwenPdfProvider(settings=settings, transport=httpx.MockTransport(respond))
    output, meta, _ = provider.extract(_pdf(), page_count=1,
                                       capture_response=lambda body, elapsed: saved.append(body))
    assert output.questions[0].question_text == "计算 1+2"
    assert "region" not in json.loads(saved[0]["choices"][0]["message"]["content"])["questions"][0]
    assert "region" not in output.questions[0].model_dump()
    assert captured["messages"][0]["content"][0]["file"]["file_data"].startswith("data:application/pdf;base64,")
    assert "file_url" not in captured["messages"][0]["content"][0]["file"]
    assert captured["max_tokens"] == 12345
    assert "全部是主体页" in captured["messages"][0]["content"][1]["text"]
    response_format = captured["response_format"]
    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["strict"] is True
    schema = response_format["json_schema"]["schema"]
    assert schema["type"] == "object"
    assert set(schema["required"]) == {"complete", "questions"}
    assert schema["additionalProperties"] is False
    assert "ModelQuestion" in schema["$defs"]
    assert captured["include_tool_usage"] is True
    assert estimate_cost(meta["usage"], settings=settings) == 0.0361
    assert estimate_cost({"prompt_tokens": 10, "completion_tokens": 2}, settings=settings) is None


def test_missing_pdf_tool_usage_uses_submitted_page_count_for_budget():
    usage = {"prompt_tokens": 18533, "completion_tokens": 15422}
    settings = Settings(question_import_s2_pdf_page_price_cny=0.02,
                        question_import_s2_input_million_price_cny=0.8,
                        question_import_s2_output_million_price_cny=2.7)
    assert estimate_cost(usage, settings=settings) is None
    assert estimate_cost(usage, settings=settings, pdf_pages=5) == 0.156466
    assert estimate_cost({"prompt_tokens": 18533}, settings=settings, pdf_pages=5) is None


def test_paused_batch_cost_is_repaired_only_when_all_calls_are_accounted_for():
    usage = {"prompt_tokens": 18533, "completion_tokens": 15422}
    batch_cost = {"cost_unknown": True, "calls": 3, "estimated_cny": 0.299266,
                  "units": [
                      {"status": "completed", "first_page": 1, "last_page": 5,
                       "response_id": "first", "usage": {**usage, "x_tools": {"pdf_page_parser": {"count": 5}}},
                       "estimated_cny": 0.148017},
                      {"status": "completed", "first_page": 5, "last_page": 9,
                       "response_id": "second", "usage": {**usage, "x_tools": {"pdf_page_parser": {"count": 5}}},
                       "estimated_cny": 0.151249},
                      {"status": "completed", "first_page": 9, "last_page": 13,
                       "response_id": "third", "usage": usage, "estimated_cny": None},
                      {"status": "pending", "first_page": 13, "last_page": 17},
                  ]}
    repaired = reconcile_completed_unit_costs(batch_cost)
    assert repaired["cost_unknown"] is False
    assert repaired["estimated_cny"] == 0.455732
    assert repaired["units"][2]["cost_estimate_basis"] == "submitted_pdf_pages"
    unknown_call = {**batch_cost, "cost_unknown": True, "calls": 4}
    assert reconcile_completed_unit_costs(unknown_call)["cost_unknown"] is True
    prior_failure = {**batch_cost, "cost_unknown": True, "accounted_response_keys": ["failed-response"]}
    assert reconcile_completed_unit_costs(prior_failure)["cost_unknown"] is True


def test_qwen_one_page_call_returns_question_answer_and_figure_location():
    captured = {}

    def respond(request: httpx.Request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"id": "figure-response", "choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"complete": True, "questions": [{**_model_question(),
                "figure_status": "complete", "figures": [{"page": 1, "asset_id": None,
                    "bbox": [450, 450, 850, 720]}]}], "source_answers": [{"original_number": "1",
                    "subquestion_number": None, "answer_text": "3", "page_start": 1, "page_end": 1,
                    "uncertain_fragments": [], "question_excerpt": None, "answer_form": "answer_only"}],
                    "unresolved_fragments": []})}}], "usage": {"prompt_tokens": 100,
                    "completion_tokens": 50, "x_tools": {"pdf_page_parser": {"count": 1}}}})

    settings = Settings(question_import_s2_api_key="test-only",
                        question_import_s2_base_url="https://example.invalid/compatible-mode/v1")
    provider = QwenPdfProvider(settings=settings, transport=httpx.MockTransport(respond))
    output, _, _ = provider.extract(_pdf(), page_count=1, include_answers=True,
                                    embedded_images=[{"asset_id": "known-image", "page": 1,
                                                      "bbox": [10, 10, 100, 100]}],
                                    page_previews=[b"\x89PNG\r\n\x1a\n"])
    assert output.questions[0].figures[0].bbox == [450, 450, 850, 720]
    assert output.source_answers[0].answer_text == "3"
    content = captured["messages"][0]["content"]
    assert [part["type"] for part in content] == ["file", "image_url", "text"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "known-image" in content[2]["text"]


def test_new_s2_batch_crops_model_figure_and_links_it_to_question(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    document = fitz.open()
    page = document.new_page(width=300, height=300)
    page.draw_line((150, 150), (240, 150), color=(0, 0, 1))
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "figure.pdf", document.tobytes())])
    document.close()
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=1, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(s2_worker, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))

    class MockProvider:
        def extract(self, _pdf_data, **kwargs):
            assert kwargs["embedded_images"] == []
            assert len(kwargs["page_previews"]) == 1
            output = parse_model_output({"complete": True, "questions": [{**_model_question(),
                "diagram_clues": ["蓝色线段"], "figure_status": "complete",
                "figures": [{"page": 1, "asset_id": None, "bbox": [450, 450, 850, 720]}]}],
                "unresolved_fragments": []}, plan_units(1, pages_per_unit=1, overlap=0)[0])
            return output, {"usage": {"prompt_tokens": 100, "completion_tokens": 50,
                            "x_tools": {"pdf_page_parser": {"count": 1}}},
                            "elapsed_seconds": 1.0, "response_id": "figure-test"}, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", MockProvider)
    assert s2_worker.process_s2_one() is True
    db.refresh(batch)
    assert batch.stage == "s2_completed"
    candidate = db.scalar(select(QuestionImportItem).where(QuestionImportItem.batch_id == batch.id))
    asset_ids = candidate.payload["content"]["asset_ids"]
    assert len(asset_ids) == 1
    assert list_images(db, batch.id)["assets"][0]["kind"] == "model_crop"
    assert candidate.payload["extraction"]["figure_status"] == "complete"


def test_qwen_prompt_limits_extraction_to_core_pages():
    captured = {}

    def respond(request: httpx.Request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                "complete": True, "questions": [_model_question()], "unresolved_fragments": [],
            })}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                      "x_tools": {"pdf_page_parser": {"count": 3}}},
        })

    settings = Settings(question_import_s2_api_key="test-only",
                        question_import_s2_base_url="https://example.invalid/compatible-mode/v1")
    provider = QwenPdfProvider(settings=settings, transport=httpx.MockTransport(respond))
    _, meta, _ = provider.extract(
        _pdf(), page_count=3, core_page_count=2)
    assert meta["prompt_version"] == PROMPT_VERSION
    prompt = captured["messages"][0]["content"][1]["text"]
    assert "前 2 页是主体页，最后 1 页是重叠页" in prompt
    assert "不要输出重叠页中新起的题" in prompt
    assert "尚未结束而把 complete 设为 false" in prompt
    assert "只要可判断独立题干起点不在本 PDF 内，就忽略这段续文" in prompt
    assert "不放入 unresolved_fragments，也不因此令 complete=false" in prompt
    assert "只有无法可靠判断某片段是否为主体页新题" in prompt
    assert "才把原文、页码及具体原因放入 unresolved_fragments，并令 complete=false" in prompt
    assert "继续提取该页其余可辨的新题" in prompt
    assert "无法辨认或无法判断归属的内容放入 unresolved_fragments" not in prompt
    _, old_meta, _ = provider.extract(_pdf(), page_count=3, core_page_count=2,
                                      prompt_version=LEGACY_PROMPT_VERSION)
    assert old_meta["prompt_version"] == LEGACY_PROMPT_VERSION
    assert "无法辨认或无法判断归属的内容放入 unresolved_fragments" in captured["messages"][0]["content"][1]["text"]


def test_combined_boundary_prompt_distinguishes_continuation_from_new_question():
    captured = []

    def respond(request: httpx.Request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"complete": True, "questions": [],
                                   "source_answers": [], "unresolved_fragments": []})}}]})

    settings = Settings(question_import_s2_api_key="test-only",
                        question_import_s2_base_url="https://example.invalid/compatible-mode/v1")
    provider = QwenPdfProvider(settings=settings, transport=httpx.MockTransport(respond))
    _, meta, _ = provider.extract(_pdf(), page_count=2, core_page_count=1, include_answers=True,
                                  page_roles=["question", "question"])
    assert meta["prompt_version"] == COMBINED_PROMPT_VERSION
    new_prompt = captured[0]["messages"][0]["content"][-1]["text"]
    assert "先根据题干、问法、排版及编号层级，判断每道独立题的题干起点" in new_prompt
    assert "主体页页首或中途可能只有上一页段已开始的题的小题、选项、图注或题干续文" in new_prompt
    assert "不放入 unresolved_fragments，也不因此令 complete=false" in new_prompt
    assert "不得仅凭编号形式、大小或是否从页首开始判断为续文" in new_prompt
    assert "同页真正开始的独立新题，即使编号重复或接续前页编号，仍须提取" in new_prompt
    assert "只有无法可靠判断某片段是否为主体页新题" in new_prompt
    assert "才把原文、页码及具体原因放入 unresolved_fragments，并令 complete=false" in new_prompt
    assert "独立题的原题号按原文填入 original_number" in new_prompt
    assert "属于同一题的小题编号保留在 subquestions" in new_prompt
    assert "不要把小题编号改写成独立题号，也不要重排题号" in new_prompt
    assert "完整重述、能独立使用" in new_prompt
    assert "无法辨认或无法判断归属的内容放入 unresolved_fragments" not in new_prompt
    _, old_meta, _ = provider.extract(_pdf(), page_count=2, core_page_count=1,
                                      include_answers=True, page_roles=["question", "question"],
                                      prompt_version=LEGACY_COMBINED_PROMPT_VERSION)
    assert old_meta["prompt_version"] == LEGACY_COMBINED_PROMPT_VERSION
    old_prompt = captured[1]["messages"][0]["content"][-1]["text"]
    assert "不要因本 PDF 缺少它的前序小题、选项或题干而放入 unresolved_fragments" in old_prompt
    assert "若不确定某段是否为独立新题，但它能完整转录，应放入 questions" in old_prompt


def test_only_flash_model_can_be_called():
    settings = Settings(question_import_s2_model="unapproved-model",
                        question_import_s2_api_key="test-only",
                        question_import_s2_base_url="https://example.invalid/compatible-mode/v1")
    with pytest.raises(ImportProblem) as error:
        QwenPdfProvider(settings=settings)
    assert error.value.code == "S2_MODEL_NOT_SUPPORTED"


def test_invalid_paid_response_is_captured_before_validation():
    captured = []

    def respond(_request: httpx.Request):
        return httpx.Response(200, json={
            "id": "invalid-response", "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"complete": True, "questions": [{**_model_question(), "is_required": True}],
                                       "unresolved_fragments": []})}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                      "x_tools": {"pdf_page_parser": {"count": 1}}},
        })

    settings = Settings(question_import_s2_api_key="test-only",
                        question_import_s2_base_url="https://example.invalid/compatible-mode/v1")
    provider = QwenPdfProvider(settings=settings, transport=httpx.MockTransport(respond))
    with pytest.raises(ImportProblem) as error:
        provider.extract(_pdf(), page_count=1,
                         capture_response=lambda body, elapsed: captured.append((body, elapsed)))
    assert error.value.code == "INVALID_MODEL_OUTPUT"
    assert captured[0][0]["id"] == "invalid-response"
    assert estimate_cost(captured[0][0]["usage"], settings=settings) == 0.020215


def test_explicit_start_and_s2_retry(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    monkeypatch.setattr(settings, "question_import_s2_enabled", False)
    with pytest.raises(ImportProblem) as disabled:
        start_s2(db, batch.id, budget_cny=2)
    assert disabled.value.code == "S2_NOT_CONFIGURED"
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    with pytest.raises(ImportProblem) as missing_token:
        start_s2(db, batch.id, budget_cny=2)
    assert missing_token.value.code == "S2_OPERATOR_REQUIRED"
    start_s2(db, batch.id, budget_cny=2, operator_token="operator-test")
    assert batch.stage == "s2_queued"
    assert batch.checkpoint["s2"]["budget_cny"] == 2
    claimed = claim_s2(db)
    assert claimed is not None and claimed[0] == batch.id
    assert claim_s2(db) is None
    batch.status = "failed"
    batch.stage = "s2_failed"
    batch.error_code = "MODEL_REQUEST_FAILED"
    batch.checkpoint = {**batch.checkpoint, "s2": {**batch.checkpoint["s2"], "cost_unknown": True,
                                                    "calls": 1, "estimated_cny": 0.2}}
    with pytest.raises(ImportProblem) as retry_without_token:
        retry_batch(db, batch.id)
    assert retry_without_token.value.code == "S2_OPERATOR_REQUIRED"
    retry_batch(db, batch.id, operator_token="operator-test")
    assert batch.stage == "s2_queued"
    assert batch.checkpoint["s2"]["budget_cny"] == 2
    assert batch.checkpoint["s2"]["cost_unknown"] is False
    assert batch.checkpoint["s2"]["unknown_cost_retries"][-1]["prior_error_code"] == "MODEL_REQUEST_FAILED"
    batch.status = "paused"
    batch.stage = "s2_budget_paused"
    batch.checkpoint = {**batch.checkpoint, "s2": {**batch.checkpoint["s2"], "cost_unknown": True}}
    start_s2(db, batch.id, budget_cny=2, operator_token="operator-test")
    assert batch.stage == "s2_queued" and batch.checkpoint["s2"]["cost_unknown"] is False
    assert len(batch.checkpoint["s2"]["unknown_cost_retries"]) == 2


def test_blank_pdf_page_is_review_warning(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "blank.pdf", _pdf())])
    pdf, pages, warnings = prepare_pdf(batch.id, batch.files[0])
    assert pdf.is_file()
    assert pages == 1
    assert any("空白" in warning for warning in warnings)


@pytest.mark.skipif(shutil.which("libreoffice") is None, reason="container LibreOffice required")
def test_docx_conversion_preserves_readable_pdf(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "sample.docx", _docx())])
    pdf, pages, warnings = prepare_pdf(batch.id, batch.files[0])
    assert pdf.is_file()
    assert pages == 1
    assert warnings
    from pypdf import PdfReader
    assert "Test question" in PdfReader(str(pdf)).pages[0].extract_text()


@pytest.mark.skipif(shutil.which("libreoffice") is None, reason="container LibreOffice required")
def test_docx_conversion_preserves_inline_word_fraction(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "math.docx", _docx_with_math())])
    pdf, pages, _ = prepare_pdf(batch.id, batch.files[0])
    assert DOCX_CONVERSION_VERSION in pdf.name
    assert pages == 1
    from pypdf import PdfReader

    text = PdfReader(str(pdf)).pages[0].extract_text()
    assert "Reciprocal of" in text and "is sought." in text
    assert "1" in text and "2" in text


@pytest.mark.skipif(shutil.which("libreoffice") is None, reason="container LibreOffice required")
def test_docx_conversion_preserves_math_nested_in_word_run(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    batch = create_batch(db, source_mode="questions_only",
                         files=[("questions", "nested-math.docx", _docx_with_nested_math())])
    pdf, pages, _ = prepare_pdf(batch.id, batch.files[0])
    assert pages == 1
    from pypdf import PdfReader
    text = PdfReader(str(pdf)).pages[0].extract_text()
    between = text.split("Reciprocal of", 1)[1].split("is sought.", 1)[0]
    assert "1" in between and "2" in between and any(sign in between for sign in ("-", "−", "﹣"))
    with zipfile.ZipFile(_path_for(batch.id, uuid.UUID(batch.files[0]["file_id"]))) as original:
        assert b"<w:r><w:rPr>" in original.read("word/document.xml")


def test_old_docx_s2_pages_cannot_resume_with_new_conversion(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "math.docx", _docx_with_math())])
    batch.stage = "awaiting_s2"
    batch.checkpoint = {"s2": {"units": [{"index": 0, "status": "done"}]}}
    db.flush()
    with pytest.raises(ImportProblem) as error:
        start_s2(db, batch.id, budget_cny=2, operator_token="operator-test")
    assert error.value.code == "S2_CONFIG_CHANGED"


def test_worker_resumes_by_unit_and_deduplicates_overlap(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", 1)
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    monkeypatch.setattr(settings, "question_import_s2_pages_per_unit", 2)
    monkeypatch.setattr(settings, "question_import_s2_overlap_pages", 1)
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()

    def session_factory():
        return Session(bind=connection, expire_on_commit=False,
                       join_transaction_mode="create_savepoint")

    monkeypatch.setattr(s2_worker, "SessionLocal", session_factory)
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 4, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    calls = []

    class MockProvider:
        def extract(self, data, *, page_count, core_page_count, capture_response=None, **kwargs):
            calls.append((page_count, core_page_count))
            first = len(calls) == 1
            question = {**_model_question(page=2 if first else 1),
                        "page_end": 3 if first else 1,
                        "question_text": "计算 1+2" if first else "计算 1 + 2。",
                        "options": [{"key": "C", "text": "甲错误，乙正确"}]}
            questions = [question]
            if first:
                questions.append({**_model_question(page=3), "original_number": "99",
                                  "question_text": "overlap-only"})
            output = parse_model_output({"complete": True, "questions": questions,
                                         "unresolved_fragments": [] if first else [{
                                             "page": 1, "text": "C. 甲错误，乙正确",
                                             "reason": "缺少题干和题号，无法判断归属"}]},
                                        plan_units(page_count, pages_per_unit=page_count, overlap=0)[0])
            return output, {"usage": {"prompt_tokens": 100, "completion_tokens": 50,
                                      "x_tools": {"pdf_page_parser": {"count": page_count}}},
                            "elapsed_seconds": 1.0, "response_id": f"response-{len(calls)}"}, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", MockProvider)
    assert s2_worker.process_s2_one() is True
    db.refresh(batch)
    assert batch.stage == "s2_queued"
    assert batch.checkpoint["s2"]["calls"] == 1
    assert s2_worker.process_s2_one() is True
    db.refresh(batch)
    assert batch.stage == "s2_completed"
    assert batch.checkpoint["s2"]["calls"] == 2
    assert calls == [(3, 2), (2, 2)]
    assert batch.checkpoint["s2"]["units"][0]["ignored_overlap_questions"] == [
        {"original_number": "99", "page_start": 3}]
    second_unit = batch.checkpoint["s2"]["units"][1]
    assert second_unit["candidate_count"] == 1
    assert second_unit["unresolved_fragments"] == []
    assert second_unit["resolved_overlap_fragments"] == []
    assert len(second_unit["overlap_suspects"]) == 1
    from app.models import QuestionImportItem
    from sqlalchemy import select
    items = list(db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch.id).order_by(QuestionImportItem.ordinal)))
    assert len(items) == 2
    from scripts.reconcile_s2_overlap import audit
    suspects, fragments = audit(batch, items)
    assert len(suspects) == 1
    assert len(fragments) == 0
    assert [item.ordinal for item in items] == [1, 2]


def test_s2_parallel_window_respects_three_call_and_budget_limits(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", 3)
    monkeypatch.setattr(settings, "question_import_s2_max_calls", 3)
    monkeypatch.setattr(settings, "question_import_s2_pdf_page_price_cny", 0.0)
    monkeypatch.setattr(settings, "question_import_s2_output_million_price_cny", 0.0)
    units = plan_units(12, pages_per_unit=4, overlap=0)
    state = {"units": [{"status": "pending"} for _ in units],
             "calls": 0, "estimated_cny": 0.0, "budget_cny": 0.16}
    assert s2_worker._parallel_window_size(state, units) == 3
    state["budget_cny"] = 0.11
    assert s2_worker._parallel_window_size(state, units) == 2
    state["budget_cny"] = 0.04
    assert s2_worker._parallel_window_size(state, units) == 1
    state["budget_cny"] = 0.16
    state["calls"] = 1
    assert s2_worker._parallel_window_size(state, units) == 2


def test_three_s2_page_units_call_model_concurrently_and_commit_in_page_order(db, tmp_path, monkeypatch):
    from threading import Barrier, Lock

    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    monkeypatch.setattr(settings, "question_import_s2_pages_per_unit", 2)
    monkeypatch.setattr(settings, "question_import_s2_overlap_pages", 1)
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", 3)
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(s2_worker, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 6, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    barrier = Barrier(3)
    lock = Lock()
    calls = []

    class Provider:
        def extract(self, _data, *, page_count, core_page_count, **_kwargs):
            barrier.wait(timeout=3)
            with lock:
                number = str(len(calls) + 1)
                calls.append(number)
            output = parse_model_output({"complete": True, "questions": [
                {**_model_question(page=1), "original_number": number,
                 "question_text": f"question {number}"}],
                "unresolved_fragments": []},
                plan_units(page_count, pages_per_unit=page_count, overlap=0)[0])
            return output, {"usage": {"prompt_tokens": 100, "completion_tokens": 50},
                            "response_id": f"s2-{number}", "elapsed_seconds": 1.0}, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", Provider)
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_completed"
    assert batch.checkpoint["s2"]["calls"] == 3
    assert len(calls) == 3
    from app.models import QuestionImportItem
    items = list(db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch.id).order_by(QuestionImportItem.ordinal)))
    assert [item.payload["source"]["page_start"] for item in items] == [1, 3, 5]


def test_expired_s2_inflight_unit_waits_for_teacher_and_accounts_saved_response(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.status = "parsing"
    batch.stage = "s2_processing"
    batch.worker_token = uuid4()
    batch.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    batch.checkpoint = {"s2": {"source_file_id": batch.files[0]["file_id"],
                                "units": [{"index": 0, "first_page": 1, "last_page": 1,
                                           "status": "pending"},
                                          {"index": 1, "first_page": 2, "last_page": 2,
                                           "status": "pending"}],
                                "inflight_units": [0, 1]}}
    usage = {"prompt_tokens": 100, "completion_tokens": 50}
    s2_worker._result_path(batch.id, batch.files[0]["file_id"], 1).write_text(json.dumps({
        "output": {}, "meta": {"usage": usage, "response_id": "saved-second"}}), encoding="utf-8")
    db.commit()
    assert claim_s2(db) is None
    db.commit()
    db.refresh(batch)
    assert batch.stage == "s2_failed" and batch.status == "failed"
    assert batch.error_code == "WORKER_TIMEOUT"
    assert batch.checkpoint["s2"].get("cost_unknown") is not True
    assert batch.checkpoint["s2"]["calls"] == 1
    assert batch.checkpoint["s2"]["estimated_cny"] == estimate_cost(usage, pdf_pages=1)


@pytest.mark.parametrize("always_fail", [False, True])
@pytest.mark.parametrize("failure_code", ["MODEL_REQUEST_FAILED", "MODEL_RESPONSE_TIMEOUT"])
def test_s2_request_failure_waits_for_teacher_retry(db, tmp_path, monkeypatch, always_fail, failure_code):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", 1)
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=1, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(s2_worker, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 1, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    calls = []

    class Provider:
        def extract(self, _data, **_kwargs):
            calls.append(1)
            if always_fail or len(calls) == 1:
                raise ImportProblem(failure_code, "request timed out")
            output = parse_model_output({"complete": True, "questions": [_model_question()],
                                         "unresolved_fragments": []}, plan_units(1, pages_per_unit=1, overlap=0)[0])
            return output, {"usage": {"prompt_tokens": 100, "completion_tokens": 50},
                            "response_id": "s2-retry-success", "elapsed_seconds": 1.0}, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", Provider)
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_failed" and batch.checkpoint["s2"].get("cost_unknown") is not True
    assert batch.error_code == failure_code
    assert "response_timeout_count" not in batch.checkpoint["s2"]["failed_unit"]
    assert batch.checkpoint["s2"]["units"][0]["first_page"] == 1
    assert batch.checkpoint["s2"]["units"][0]["last_page"] == 1
    assert not s2_worker.process_s2_one()
    assert len(calls) == 1
    retry_batch(db, batch.id, operator_token="operator-test")
    db.commit()
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    if always_fail:
        assert batch.stage == "s2_failed" and len(calls) == 2
        assert batch.checkpoint["s2"]["calls"] == 0
        assert "response_timeout_count" not in batch.checkpoint["s2"]["failed_unit"]
    else:
        assert batch.stage == "s2_completed" and len(calls) == 2
        assert batch.checkpoint["s2"]["calls"] == 1


@pytest.mark.parametrize("failure_code,expected_calls", [
    ("INCOMPLETE_MODEL_OUTPUT", 4), ("MODEL_RESPONSE_TIMEOUT", 3),
])
def test_s2_parallel_failure_keeps_paid_later_result_for_retry(
        db, tmp_path, monkeypatch, failure_code, expected_calls):
    from threading import Barrier

    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    monkeypatch.setattr(settings, "question_import_s2_pages_per_unit", 4)
    monkeypatch.setattr(settings, "question_import_s2_overlap_pages", 1)
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", 2)
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=2, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(s2_worker, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 8, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    barrier = Barrier(2)
    calls = []

    class Provider:
        def extract(self, _data, *, page_count, core_page_count, capture_response, **_kwargs):
            barrier.wait(timeout=3)
            calls.append(page_count)
            if page_count == 5:
                if failure_code == "INCOMPLETE_MODEL_OUTPUT":
                    capture_response({"id": "paid-failed-first", "usage": {
                        "prompt_tokens": 100, "completion_tokens": 50,
                        "x_tools": {"pdf_page_parser": {"count": page_count}}}}, 1.0)
                raise ImportProblem(failure_code, "first page unit failed")
            output = parse_model_output({"complete": True, "questions": [
                {**_model_question(page=1), "original_number": str(page_count),
                 "question_text": f"question {page_count}"}],
                "unresolved_fragments": []},
                plan_units(page_count, pages_per_unit=page_count, overlap=0)[0])
            return output, {"usage": {"prompt_tokens": 100, "completion_tokens": 50,
                                      "x_tools": {"pdf_page_parser": {"count": page_count}}},
                            "response_id": str(uuid4()), "elapsed_seconds": 1.0}, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", Provider)
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_failed"
    assert batch.checkpoint["s2"]["calls"] == (2 if failure_code == "INCOMPLETE_MODEL_OUTPUT" else 1)
    assert s2_worker._result_path(batch.id, batch.files[0]["file_id"], 1).is_file()
    retry_batch(db, batch.id, operator_token="operator-test")
    db.commit()
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_queued"
    assert [(unit["first_page"], unit["core_last_page"], unit["last_page"])
            for unit in batch.checkpoint["s2"]["units"][:2]] == [(1, 2, 3), (3, 4, 5)]
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_completed"
    assert batch.checkpoint["s2"]["calls"] == expected_calls
    assert sorted(calls) == [3, 3, 4, 5]


def test_timeout_retry_splits_middle_unit_without_losing_later_response_slots():
    units = plan_units(15, pages_per_unit=4, overlap=1)
    state = {"page_count": 15,
             "units": [{**unit.__dict__, "status": "completed" if unit.index == 0 else "pending"}
                       for unit in units],
             "failed_unit": {"index": 1, "code": "MODEL_RESPONSE_TIMEOUT"},
             "inflight_units": [1, 2, 3]}
    assert s2_worker._adapt_incomplete_unit(state, uuid4(), str(uuid4()))
    assert [(unit["index"], unit["first_page"], unit["core_last_page"],
             unit["last_page"], unit["artifact_slot"]) for unit in state["units"]] == [
        (0, 1, 4, 5, 0),
        (1, 5, 6, 7, 1),
        (2, 7, 8, 9, "1-split-1"),
        (3, 9, 12, 13, 2),
        (4, 13, 15, 15, 3),
    ]
    assert state["inflight_units"] == []


def test_failed_response_cost_is_counted_and_retry_calls_again(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=1, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()

    def session_factory():
        return Session(bind=connection, expire_on_commit=False,
                       join_transaction_mode="create_savepoint")

    monkeypatch.setattr(s2_worker, "SessionLocal", session_factory)
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 1, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    calls = []

    class ResponseProvider:
        def extract(self, _data, *, page_count, core_page_count, capture_response, **kwargs):
            calls.append(len(calls) + 1)
            content = "[]" if len(calls) == 1 else json.dumps({"complete": True, "questions": [_model_question()],
                                                                 "unresolved_fragments": []})
            body = {"id": f"response-{len(calls)}", "choices": [{"finish_reason": "stop", "message": {
                "content": content}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                          "x_tools": {"pdf_page_parser": {"count": 1}}}}
            capture_response(body, 1.0)
            output, meta = decode_qwen_response(body, page_count=page_count, elapsed=1.0,
                                                model=settings.question_import_s2_model)
            return output, meta, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", ResponseProvider)
    assert s2_worker.process_s2_one() is True
    db.refresh(batch)
    assert batch.stage == "s2_failed"
    assert batch.checkpoint["s2"]["estimated_cny"] == 0.020215
    assert batch.checkpoint["s2"]["calls"] == 1
    retry_batch(db, batch.id, operator_token="operator-test")
    db.commit()
    assert s2_worker.process_s2_one() is True
    db.refresh(batch)
    assert batch.stage == "s2_completed"
    assert batch.checkpoint["s2"]["estimated_cny"] == 0.04043
    assert batch.checkpoint["s2"]["calls"] == 2
    assert calls == [1, 2]
    source = next(file for file in batch.files if file["role"] == "questions")
    prior = s2_worker._result_path(batch.id, source["file_id"], 0).with_suffix(".json.prior.json")
    assert json.loads(prior.read_text(encoding="utf-8"))["raw_response"]["id"] == "response-1"


@pytest.mark.parametrize("legacy_review_error", [False, True])
@pytest.mark.parametrize("retry_succeeds", [False, True])
def test_teacher_retry_calls_model_again_for_incomplete_single_page(
        db, tmp_path, monkeypatch, legacy_review_error, retry_succeeds):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=1, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(s2_worker, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 1, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    calls = []

    class ResponseProvider:
        def extract(self, _data, *, page_count, capture_response, **_kwargs):
            calls.append(page_count)
            body = {"id": f"single-page-{len(calls)}", "choices": [{"finish_reason": "stop",
                "message": {"content": json.dumps({"complete": len(calls) > 1 and retry_succeeds,
                    "questions": [_model_question()], "unresolved_fragments": []})}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                          "x_tools": {"pdf_page_parser": {"count": 1}}}}
            capture_response(body, 1.0)
            output, meta = decode_qwen_response(body, page_count=page_count, elapsed=1.0,
                                                model=settings.question_import_s2_model)
            return output, meta, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", ResponseProvider)
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_failed" and batch.error_code == "INCOMPLETE_MODEL_OUTPUT"
    if legacy_review_error:
        batch.error_code = "S2_REVIEW_REQUIRED"
        batch.error_message = "第 1 页无法继续缩小识别页段；请联系管理员"
        db.commit()
    retry_batch(db, batch.id, operator_token="operator-test")
    db.commit()
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == ("s2_completed" if retry_succeeds else "s2_failed")
    if not retry_succeeds:
        assert batch.error_code == "INCOMPLETE_MODEL_OUTPUT"
    assert batch.checkpoint["s2"]["calls"] == 2
    assert batch.checkpoint["s2"]["recovery_history"][-1]["action"] == "retry_single_page"
    assert calls == [1, 1]
    source = next(file for file in batch.files if file["role"] == "questions")
    prior = s2_worker._result_path(batch.id, source["file_id"], 0).with_suffix(".json.prior.json")
    assert json.loads(prior.read_text(encoding="utf-8"))["raw_response"]["id"] == "single-page-1"


def test_incomplete_retry_replans_failed_unit_without_restarting_batch(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", 1)
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    monkeypatch.setattr(settings, "question_import_s2_pages_per_unit", 4)
    monkeypatch.setattr(settings, "question_import_s2_overlap_pages", 1)
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=1, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()

    def session_factory():
        return Session(bind=connection, expire_on_commit=False,
                       join_transaction_mode="create_savepoint")

    monkeypatch.setattr(s2_worker, "SessionLocal", session_factory)
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 4, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    calls = []

    class ResponseProvider:
        def extract(self, _data, *, page_count, core_page_count, capture_response, **kwargs):
            calls.append((page_count, core_page_count))
            body = {"id": f"response-{len(calls)}", "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"complete": len(calls) > 1,
                                       "questions": [_model_question()], "unresolved_fragments": []})}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                          "x_tools": {"pdf_page_parser": {"count": page_count}}}}
            capture_response(body, 1.0)
            output, meta = decode_qwen_response(body, page_count=page_count, elapsed=1.0,
                                                model=settings.question_import_s2_model)
            return output, meta, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", ResponseProvider)
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_failed"
    assert batch.error_code == "INCOMPLETE_MODEL_OUTPUT"
    retry_batch(db, batch.id, operator_token="operator-test")
    db.commit()
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_queued"
    assert [(u["index"], u["core_last_page"], u["last_page"], u["status"])
            for u in batch.checkpoint["s2"]["units"]] == [
                (0, 2, 3, "completed"), (1, 4, 4, "pending")]
    assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_completed"
    assert batch.checkpoint["s2"]["calls"] == 3
    assert calls == [(4, 4), (3, 2), (2, 2)]


@pytest.mark.parametrize("parallel_units,recover_during_run,orphan_covered", [
    (1, False, True), (1, False, False), (1, True, True), (2, True, True),
    (1, True, False), (2, True, False),
])
def test_incomplete_reply_reuses_covered_or_preserves_partial_for_review(
        db, tmp_path, monkeypatch, parallel_units, recover_during_run, orphan_covered):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_parallel_units", parallel_units)
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-only")
    monkeypatch.setattr(settings, "question_import_s2_operator_token", "operator-test")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/compatible-mode/v1")
    monkeypatch.setattr(settings, "question_import_s2_pages_per_unit", 4)
    monkeypatch.setattr(settings, "question_import_s2_overlap_pages", 1)
    batch = create_batch(db, source_mode="questions_only", files=[("questions", "one.pdf", _pdf())])
    batch.stage = "awaiting_s2"
    db.flush()
    start_s2(db, batch.id, budget_cny=1, operator_token="operator-test")
    db.commit()
    connection = db.get_bind()
    monkeypatch.setattr(s2_worker, "SessionLocal", lambda: Session(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"))
    monkeypatch.setattr(s2_worker, "prepare_pdf", lambda *_: (tmp_path / "unused.pdf", 6, []))
    monkeypatch.setattr(s2_worker, "pdf_unit_bytes", lambda *_: _pdf())
    calls = []
    original_recovery = s2_worker._covered_overlap_reply
    original_reviewable = s2_worker._reviewable_incomplete_reply
    recovery_enabled = [recover_during_run]

    def covered_reply(*args, **kwargs):
        return original_recovery(*args, **kwargs) if recovery_enabled[0] else None

    monkeypatch.setattr(s2_worker, "_covered_overlap_reply", covered_reply)

    def reviewable_reply(*args, **kwargs):
        return original_reviewable(*args, **kwargs) if recovery_enabled[0] else None

    monkeypatch.setattr(s2_worker, "_reviewable_incomplete_reply", reviewable_reply)
    fragment = ("(2)利用上述方法比较\\(-\\frac{43}{126}\\)与\\(-\\frac{79}{243}\\)的大小."
                if orphan_covered else "第11题的题干被遮挡，无法完整辨认")

    class ResponseProvider:
        def extract(self, _data, *, page_count, capture_response, **_kwargs):
            calls.append(page_count)
            if page_count == 5:
                question = {**_model_question(page=4), "original_number": "9",
                            "question_text": "请阅读材料，并解决问题",
                            "subquestions": ["(2)利用上述方法比较 -43/126 与 -79/243 的大小."],
                            "page_end": 5}
                content = {"complete": True, "questions": [question], "unresolved_fragments": []}
            else:
                question = {**_model_question(page=2), "original_number": "10",
                            "question_text": "计算 3+4"}
                content = {"complete": False, "questions": [question],
                           "unresolved_fragments": [{"page": 1, "text": fragment,
                                                     "reason": "缺少题号与题干，无法判断归属"}]}
            body = {"id": f"reply-{page_count}", "choices": [{"finish_reason": "stop",
                "message": {"content": json.dumps(content, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 50,
                          "x_tools": {"pdf_page_parser": {"count": page_count}}}}
            capture_response(body, 1.0)
            output, meta = decode_qwen_response(body, page_count=page_count, elapsed=1.0,
                                                model=settings.question_import_s2_model)
            return output, meta, 1.0

    monkeypatch.setattr(s2_worker, "QwenPdfProvider", ResponseProvider)
    assert s2_worker.process_s2_one()
    if parallel_units == 1:
        assert s2_worker.process_s2_one()
    if not recover_during_run:
        db.refresh(batch)
        assert batch.stage == "s2_failed" and batch.error_code == "INCOMPLETE_MODEL_OUTPUT"
        checkpoint = dict(batch.checkpoint)
        checkpoint["s2"] = {**checkpoint["s2"], "budget_cny": checkpoint["s2"]["estimated_cny"]}
        batch.checkpoint = checkpoint
        db.commit()
        recovery_enabled[0] = True
        retry_batch(db, batch.id, operator_token="operator-test")
        db.commit()
        assert s2_worker.process_s2_one()
    db.refresh(batch)
    assert batch.stage == "s2_completed"
    assert batch.checkpoint["s2"]["calls"] == 2
    assert sorted(calls) == [2, 5]
    assert len(batch.checkpoint["s2"]["units"]) == 2
    assert batch.checkpoint["s2"]["units"][1]["candidate_count"] == 1
    second = batch.checkpoint["s2"]["units"][1]
    if orphan_covered:
        assert second["unresolved_fragments"] == []
        assert second["resolved_overlap_fragments"][0]["page"] == 5
        assert second["incomplete_review_required"] is False
    else:
        assert second["unresolved_fragments"] == [{
            "page": 5, "text": fragment, "reason": "缺少题号与题干，无法判断归属"}]
        assert second["incomplete_review_required"] is True
        assert second["resolved_overlap_fragments"] == []
        issues = list_review_issues(db, batch.id)
        assert len(issues) == 1 and issues[0]["kind"] == "fragment"
        assert issues[0]["fragment_text"] == fragment
    if not recover_during_run:
        assert batch.checkpoint["s2"]["recovery_history"][-1]["action"] == (
            "reuse_covered_overlap_response" if orphan_covered
            else "reuse_incomplete_response_for_review")

