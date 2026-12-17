from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.database import SessionLocal, get_db
from app.main import app
from app.models import Assignment, PaperInstance, Question, SchoolClass, Student
from app.schemas.questions import QuestionAnswerItemInput
from app.services.grading.contracts import GradeResult
from app.services.paper_snapshots import new_item, snapshot_payload
from app.services.question_review import (
    QuestionReviewValidation, _check_single_numeric_reference, prepare_pool_review,
    validate_review_items,
)


def test_self_grade_failure_is_explained_in_chinese():
    long_answer = QuestionAnswerItemInput(item_id="answer-1", answer="甲" * 513, answer_match_type="exact")
    with pytest.raises(QuestionReviewValidation) as caught:
        prepare_pool_review("fill_blank", [long_answer])
    assert "最多 512 个字符" in str(caught.value)
    assert "standard_answer_does_not_self_grade" not in str(caught.value)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("7" * 129, "超过 128 个字符"), ("7" * 121, "超过当前判分器的计算范围")],
)
def test_numeric_self_grade_failure_identifies_answer_item(answer, expected):
    items = [
        QuestionAnswerItemInput(item_id="first", answer="3", answer_match_type="numeric"),
        QuestionAnswerItemInput(item_id="second", answer=answer, answer_match_type="numeric"),
    ]
    with pytest.raises(QuestionReviewValidation) as caught:
        prepare_pool_review("fill_blank", items)
    assert "答案项 2：数值" in str(caught.value)
    assert expected in str(caught.value)
    assert "standard_answer_does_not_self_grade" not in str(caught.value)


def test_unexpected_self_grade_failure_is_reported_as_system_issue(monkeypatch):
    from app.services import question_review

    monkeypatch.setattr(question_review, "pool_answer_issues", lambda *_: ["standard_answer_does_not_self_grade"])
    monkeypatch.setattr(question_review, "grade_answer", lambda *_args, **_kwargs: GradeResult(
        None, "needs_review", None, "group_item_needs_review", "group", {},
        ({"item_id": "sub_1.blank_1", "is_correct": None, "reason_code": "invalid_rule_snapshot"},),
    ))
    with pytest.raises(QuestionReviewValidation) as caught:
        prepare_pool_review("fill_blank", [
            QuestionAnswerItemInput(item_id="first", answer="3", answer_match_type="numeric"),
        ])
    assert "答案项 1：判分校验异常" in str(caught.value)
    assert "可选择仅题目入库" in str(caught.value)
    assert "联系维护人员" not in str(caught.value)
    assert "invalid_rule_snapshot" not in str(caught.value)


def test_four_set_answers_can_be_reviewed_as_separate_units():
    answers = ["5, 125.73, 0.3, +5\\frac{1}{4}", "5, -1, 0, -6",
               "-1, -6, -3\\frac{1}{2}, -0.72",
               "125.73, 0.3, -3\\frac{1}{2}, +5\\frac{1}{4}, -0.72"]
    items = [QuestionAnswerItemInput(item_id=f"answer-{number}", subquestion_no=1,
                                     blank_no=number, answer=value, answer_match_type="exact")
             for number, value in enumerate(answers, start=1)]
    answer, _ = prepare_pool_review("fill_blank", items)
    assert len(answer["items"]) == 4


def test_single_numeric_reference_must_be_accepted_by_its_scoring_rule():
    item = QuestionAnswerItemInput(
        item_id="sub_1.blank_1", answer="3", answer_match_type="numeric",
    )
    _, rules = prepare_pool_review("fill_blank", [item])
    with pytest.raises(QuestionReviewValidation, match="参考答案中的单个数值与判分项不一致"):
        _check_single_numeric_reference("fill_blank", "2", [item], rules)
    with pytest.raises(QuestionReviewValidation):
        _check_single_numeric_reference("fill_blank", r"\(2\)", [item], rules)

    accepted = item.model_copy(update={"accepted_answers": ["2"]})
    _, accepted_rules = prepare_pool_review("fill_blank", [accepted])
    _check_single_numeric_reference("fill_blank", "2", [accepted], accepted_rules)
    equivalent = item.model_copy(update={"answer": "3.0"})
    _, equivalent_rules = prepare_pool_review("fill_blank", [equivalent])
    _check_single_numeric_reference("fill_blank", "3", [equivalent], equivalent_rules)
    exact = item.model_copy(update={"answer_match_type": "exact"})
    _, exact_rules = prepare_pool_review("fill_blank", [exact])
    with pytest.raises(QuestionReviewValidation):
        _check_single_numeric_reference("fill_blank", "2", [exact], exact_rules)
    _check_single_numeric_reference("fill_blank", "答案：2", [item], rules)
    _check_single_numeric_reference("fill_blank", "2", [item, item], rules)
from app.services.seed_importer import _preserve_reviewed_answer


@pytest.fixture
def db():
    with SessionLocal() as session:
        try:
            yield session
        finally:
            session.rollback()


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as value:
            yield value
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_review_validation_is_scoped_and_rejects_unresolved_assets():
    validate_review_items(
        "fill_blank",
        [{"item_id": "1", "answer": r"\frac{1}{2}", "answer_match_type": "latex_exact"}],
    )
    with pytest.raises(QuestionReviewValidation):
        validate_review_items(
            "solution",
            [{"item_id": "1", "answer": "42", "answer_match_type": "exact"}],
        )
    validate_review_items(
        "solution",
        [{"item_id": "1", "answer": "解题过程", "answer_match_type": "manual"}],
    )
    with pytest.raises(QuestionReviewValidation):
        validate_review_items(
            "fill_blank",
            [{"item_id": "1", "answer": "[ASSET:missing.wmf]", "answer_match_type": "exact"}],
        )


def _reviewable_fill_blank(db):
    # The shared 77-question catalog may have no pending fill-blank questions.
    question = db.scalar(select(Question).where(
        Question.question_type == "fill_blank", Question.archived_at.is_(None),
    ).order_by(Question.source_question_number).limit(1))
    assert question is not None
    question.grading_readiness = "raw_answer_only"
    question.correct_answer = None
    question.answer_match_type = None
    question.answer_normalization_rule = {}
    db.flush()
    return question


def test_teacher_can_save_draft_then_promote_fill_blank(client, db):
    question = _reviewable_fill_blank(db)
    original_revision = question.review_revision
    body = {
        "expected_review_revision": original_revision,
        "reviewer_name": "测试教师",
        "review_note": "事务内测试，不写入演示库",
        "items": [
            {"item_id": "blank_1", "answer": "-2.5", "answer_match_type": "numeric"},
            {
                "item_id": "blank_2",
                "answer": r"\frac{1}{2}",
                "answer_match_type": "latex_exact",
            },
        ],
    }

    saved = client.put(f"/api/v1/questions/{question.id}/review-draft", json=body)
    assert saved.status_code == 200, saved.text
    saved_body = saved.json()
    assert saved_body["grading_readiness"] == "raw_answer_only"
    assert saved_body["review_revision"] == original_revision + 1
    assert saved_body["review_history"][-1]["type"] == "draft_saved"

    stale = client.put(
        f"/api/v1/questions/{question.id}/review-draft",
        json=body | {"reviewer_name": "另一位教师"},
    )
    assert stale.status_code == 409

    promoted = client.post(
        f"/api/v1/questions/{question.id}/promote",
        json=body | {
            "expected_review_revision": saved_body["review_revision"],
            "review_note": "已逐项确认",
        },
    )
    assert promoted.status_code == 200, promoted.text
    promoted_body = promoted.json()
    assert promoted_body["grading_readiness"] == "machine_ready"
    assert promoted_body["review_history"][-1]["type"] == "promoted"
    assert promoted_body["reviewed_by"] == "本地开发"

    withdrawn = client.post(
        f"/api/v1/questions/{question.id}/withdraw",
        json={
            "expected_review_revision": promoted_body["review_revision"],
            "reviewer_name": "测试教师",
            "review_note": "发现答案需要再次核对",
        },
    )
    assert withdrawn.status_code == 200, withdrawn.text
    withdrawn_body = withdrawn.json()
    assert withdrawn_body["grading_readiness"] == "raw_answer_only"
    assert withdrawn_body["review_history"][-1]["type"] == "withdrawn"

    resaved = client.put(
        f"/api/v1/questions/{question.id}/review-draft",
        json=body | {"expected_review_revision": withdrawn_body["review_revision"]},
    )
    assert resaved.status_code == 200, resaved.text
    assert resaved.json()["review_history"][-1]["type"] == "draft_saved"


def test_question_cannot_enter_machine_ready_pool_with_unlabeled_literacy(client, db):
    question = _reviewable_fill_blank(db)
    question.core_literacy = "待标注"
    db.flush()

    response = client.post(
        f"/api/v1/questions/{question.id}/promote",
        json={
            "expected_review_revision": question.review_revision,
            "reviewer_name": "测试教师",
            "review_note": "核心素养准入校验",
            "items": [
                {"item_id": "blank_1", "answer": "1", "answer_match_type": "numeric"}
            ],
        },
    )
    assert response.status_code == 422, response.text
    assert "正式核心素养" in response.json()["message"]
    db.refresh(question)
    assert question.grading_readiness == "raw_answer_only"


def test_paper_publish_rejects_invalid_literacy_snapshot(client, db):
    school_class = SchoolClass(name="发布校验班-" + uuid4().hex[:12])
    db.add(school_class)
    db.flush()
    student = Student(
        student_code="PUB" + uuid4().hex[:20], display_name="发布校验学生",
        class_id=school_class.id, class_name=school_class.name,
    )
    db.add(student)
    db.flush()
    question = db.scalar(
        select(Question)
        .where(
            Question.grading_readiness == "machine_ready",
            Question.archived_at.is_(None),
        )
        .order_by(Question.original_qid)
    )
    assert question is not None
    assignment = Assignment(
        title="非法素养快照发布测试",
        class_id=student.class_id,
        chapter_code=question.chapter_code,
        teaching_scope={},
        generation_config={},
        assignment_type="practice",
    )
    db.add(assignment)
    db.flush()
    paper = PaperInstance(
        assignment_id=assignment.id,
        student_id=student.id,
        version_no=1,
        status="draft",
        recommendation_audit={"requested_count": 1},
        edit_history=[],
        edit_revision=1,
    )
    db.add(paper)
    db.flush()
    payload = snapshot_payload(question)
    payload["question_snapshot"]["core_literacy"] = "待标注"
    db.add(new_item(
        paper_id=paper.id,
        order_no=1,
        payload=payload,
        selection_audit={"source_module": "required"},
    ))
    db.flush()

    response = client.post(
        f"/api/v1/paper-instances/{paper.id}/publish",
        json={"expected_edit_revision": 1},
    )
    assert response.status_code == 422, response.text
    assert "核心素养标签无效" in response.json()["message"]
    db.refresh(paper)
    assert paper.status == "draft"


def test_choice_answer_must_be_single_option():
    with pytest.raises(QuestionReviewValidation):
        validate_review_items(
            "choice",
            [{"item_id": uuid4().hex, "answer": "AB", "answer_match_type": "choice"}],
        )


def test_true_false_review_accepts_only_canonical_answers():
    validate_review_items(
        "true_false",
        [
            {"item_id": "1", "answer": "正确", "answer_match_type": "exact"},
            {"item_id": "2", "answer": "错误", "answer_match_type": "exact"},
        ],
    )
    with pytest.raises(QuestionReviewValidation):
        validate_review_items(
            "true_false",
            [{"item_id": "1", "answer": "√", "answer_match_type": "exact"}],
        )


def test_seed_refresh_preserves_teacher_reviewed_answer():
    question = type("ReviewedQuestion", (), {"review_history": [{"type": "draft_saved"}]})()
    values = {
        "question_text": "可更新的来源题干",
        "correct_answer": "来源答案",
        "answer_match_type": "exact",
        "answer_normalization_rule": {},
        "grading_readiness": "raw_answer_only",
        "import_issues": ["answer_items_not_structured"],
    }
    _preserve_reviewed_answer(question, values)
    assert values == {"question_text": "可更新的来源题干"}
