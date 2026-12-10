from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.database import SessionLocal, get_db
from app.main import app
from app.models import (
    Assignment, ExamPoint, KnowledgePoint, PaperInstance, PaperInstanceItem,
    Question, Student,
)
from app.schemas.assignments import AssignmentCreateRequest
from app.services.knowledge_catalog import formal_kp, formal_literacy_dimensions
from app.services.paper_generation import request_fingerprint
from app.services.recommendations import required_question_candidates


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


def _clone(db, template, **changes):
    values = {
        column.name: deepcopy(getattr(template, column.name))
        for column in Question.__table__.columns
        if column.name not in {
            "id", "original_qid", "created_at", "updated_at",
            "import_batch_id", "import_item_id", "archived_at", "archived_by",
        }
    }
    values.update(
        original_qid="test.required-exam." + uuid4().hex,
        difficulty=1,
        is_required=True,
    )
    values.update(changes)
    question = Question(**values)
    db.add(question)
    db.flush()
    return question


@pytest.fixture
def scope(db):
    template, knowledge_point = db.execute(
        select(Question, KnowledgePoint)
        .join(KnowledgePoint, KnowledgePoint.id == Question.main_knowledge_point_id)
        .where(
            Question.archived_at.is_(None),
            Question.question_type.in_(("choice", "fill_blank", "true_false")),
            Question.grading_readiness == "machine_ready",
            Question.source_review_status == "reviewed",
        )
        .order_by(Question.original_qid)
    ).first()
    assert template.grade == formal_kp(knowledge_point.code)["grade"]
    literacy = knowledge_point.core_competencies[0]
    student = db.scalar(select(Student).where(
        Student.archived_at.is_(None), Student.class_id.is_not(None),
    ).order_by(Student.student_code))
    assert student is not None
    default = db.scalar(select(ExamPoint).where(
        ExamPoint.knowledge_point_key == knowledge_point.code,
        ExamPoint.is_default.is_(True),
    ))
    assert default is not None
    points = [ExamPoint(
        knowledge_point_key=knowledge_point.code,
        name="动态组卷考点-" + uuid4().hex,
        is_default=False,
        sort_order=1000 + index,
    ) for index in range(3)]
    db.add_all(points)
    db.flush()
    selected = [_clone(
        db, template, exam_point_id=point.id, core_literacy=literacy,
    ) for point in points[:2]]
    implicit_default = _clone(
        db, template, exam_point_id=None, core_literacy=literacy,
    )
    explicit_default = _clone(
        db, template, exam_point_id=default.id, core_literacy=literacy,
    )
    # Supply every possible personalized target star without relying on seed
    # inventory or on which mastery score the selected student currently has.
    for difficulty in range(1, 6):
        for _ in range(3):
            _clone(
                db, template, is_required=False, difficulty=difficulty,
                exam_point_id=None, core_literacy=literacy,
            )
    return {
        "template": template, "kp": knowledge_point, "student": student,
        "literacy": literacy, "points": points, "selected": selected,
        "default": default, "defaults": [implicit_default, explicit_default],
    }


def _body(scope, point_ids, *, count=1):
    question, knowledge_point = scope["template"], scope["kp"]
    return {
        "title": "必做题考点筛选测试",
        "idempotency_key": "required-exam-" + uuid4().hex,
        "class_id": str(scope["student"].class_id),
        "student_ids": [str(scope["student"].id)],
        "recommendation_parameters": {
            "chapter_code": question.chapter_code,
            "chapter_codes": [question.chapter_code],
            "grade_codes": [question.grade],
            "new_knowledge_point_codes": [knowledge_point.code],
            "new_count": count, "review_count": 0, "avoid_recent_days": 0,
        },
        "filter_config": {
            "grade_codes": [question.grade],
            "chapter_codes": [question.chapter_code],
            "required": {
                "knowledge_point_codes": [knowledge_point.code],
                "exam_point_ids": [str(point_id) for point_id in point_ids],
                "core_literacies": [scope["literacy"]],
                "difficulty_counts": {"1": count},
            },
            "personalized": {
                "knowledge_point_codes": [knowledge_point.code],
                "primary_competency": scope["literacy"], "question_count": 3,
            },
        },
    }


def _preview(client, body):
    return client.post("/api/v1/assignments/preview", json={
        key: value for key, value in body.items()
        if key not in {"title", "idempotency_key"}
    })


def _required_ids(items):
    return {
        UUID(item["question_id"]) for item in items
        if item.get("source_module", item.get("selection_audit", {}).get("source_module")) == "required"
    }


@pytest.mark.parametrize("point_count", [1, 2])
def test_dynamic_exam_point_preview_and_creation_match(client, db, scope, point_count):
    points = scope["points"][:point_count]
    body = _body(scope, [point.id for point in points], count=point_count)
    if point_count == 1:
        # With no explicit KP selection the exam point still intersects the
        # selected grade/chapter scope instead of falling back to legacy params.
        body["filter_config"]["required"]["knowledge_point_codes"] = []
    expected = {question.id for question in scope["selected"][:point_count]}
    preview = _preview(client, body)
    assert preview.status_code == 200, preview.text
    recommendation = preview.json()["students"][0]["recommendation"]
    assert _required_ids(recommendation["items"]) == expected
    assert recommendation["new_shortfall"] == 0

    points[0].name = "重命名后的动态考点-" + uuid4().hex
    db.flush()
    created = client.post("/api/v1/assignments", json=body)
    assert created.status_code == 201, created.text
    result = created.json()
    assignment = db.get(Assignment, UUID(result["id"]))
    persisted = assignment.generation_config["filter_config"]["required"]["exam_point_ids"]
    assert persisted == [str(point.id) for point in points]
    assert assignment.teaching_scope["filter_config"]["required"]["exam_point_ids"] == persisted
    assert assignment.generation_config["required_exam_points"][0]["name"] == points[0].name
    paper = client.get(f"/api/v1/paper-instances/{result['papers'][0]['id']}")
    assert paper.status_code == 200, paper.text
    assert _required_ids(paper.json()["items"]) == expected


def test_default_exam_point_includes_implicit_and_explicit_assignments(db, scope):
    def candidates(point_ids):
        return {item.question_id for item in required_question_candidates(
            db, [scope["template"].chapter_code], [scope["template"].grade],
            [scope["kp"].code], [scope["literacy"]], exam_point_ids=point_ids,
        )}

    defaults = {question.id for question in scope["defaults"]}
    custom = {question.id for question in scope["selected"]}
    only_default = candidates([scope["default"].id])
    assert defaults <= only_default
    assert only_default.isdisjoint(custom)
    multiple = candidates([scope["default"].id, scope["points"][0].id])
    assert defaults | {scope["selected"][0].id} <= multiple
    assert scope["selected"][1].id not in multiple
    assert defaults | custom <= candidates([])


def test_exam_point_intersects_existing_filters_and_exact_difficulty(client, db, scope):
    template, point = scope["template"], scope["points"][0]
    other_literacy = next(name for name in formal_literacy_dimensions() if name != scope["literacy"])
    rejected = [
        _clone(db, template, exam_point_id=point.id, core_literacy=other_literacy),
        _clone(db, template, exam_point_id=point.id, core_literacy=scope["literacy"], grade="范围外年级"),
        _clone(db, template, exam_point_id=point.id, core_literacy=scope["literacy"], chapter_code="范围外章节"),
        _clone(db, template, exam_point_id=point.id, core_literacy=scope["literacy"], is_required=False),
        _clone(db, template, exam_point_id=point.id, core_literacy=scope["literacy"], difficulty=2),
        _clone(db, template, exam_point_id=point.id, core_literacy=scope["literacy"], source_review_status="pending"),
    ]
    preview = _preview(client, _body(scope, [point.id], count=2))
    assert preview.status_code == 200, preview.text
    recommendation = preview.json()["students"][0]["recommendation"]
    assert _required_ids(recommendation["items"]) == {scope["selected"][0].id}
    assert recommendation["new_shortfall"] == 1
    assert _required_ids(recommendation["items"]).isdisjoint({question.id for question in rejected})


def test_empty_selected_exam_point_reports_shortfall_without_fallback(client, db, scope):
    body = _body(scope, [scope["points"][2].id])
    preview = _preview(client, body)
    assert preview.status_code == 200, preview.text
    recommendation = preview.json()["students"][0]["recommendation"]
    assert _required_ids(recommendation["items"]) == set()
    assert recommendation["new_shortfall"] == 1
    created = client.post("/api/v1/assignments", json=body)
    assert created.status_code == 201, created.text
    paper = db.get(PaperInstance, UUID(created.json()["papers"][0]["id"]))
    assert paper.recommendation_audit["new_shortfall"] == 1
    items = list(db.scalars(select(PaperInstanceItem).where(
        PaperInstanceItem.paper_instance_id == paper.id,
    )))
    assert all(item.selection_audit["source_module"] != "required" for item in items)


@pytest.mark.parametrize("invalid, message", [
    ("unknown", "必做题考点不存在"),
    ("knowledge", "必做题考点不属于所选必做题知识点"),
    ("chapter", "必做题考点不属于所选章节"),
    ("grade", "必做题考点不属于所选年级"),
    # Custom validator messages are scrubbed to avoid reflecting secret input.
    ("duplicate", "Invalid value"),
    ("malformed", "uuid"),
])
def test_invalid_exam_point_filters_rejected_by_preview_and_creation(client, db, scope, invalid, message):
    body = _body(scope, [scope["points"][0].id])
    config = body["filter_config"]
    if invalid == "unknown":
        config["required"]["exam_point_ids"] = [str(uuid4())]
    elif invalid == "knowledge":
        config["required"]["knowledge_point_codes"] = ["different.knowledge.point"]
    elif invalid == "chapter":
        config["chapter_codes"] = ["different.chapter"]
    elif invalid == "grade":
        config["grade_codes"] = ["different.grade"]
    elif invalid == "duplicate":
        config["required"]["exam_point_ids"] *= 2
    else:
        config["required"]["exam_point_ids"] = ["invalid-uuid"]
    before = db.scalar(select(func.count(Assignment.id)))
    for response in [_preview(client, body), client.post("/api/v1/assignments", json=body)]:
        assert response.status_code == 422, response.text
        assert message in response.text
    assert db.scalar(select(func.count(Assignment.id))) == before


def test_omitted_exam_points_preserve_existing_request_fingerprint(scope):
    body = _body(scope, [])
    request = AssignmentCreateRequest.model_validate(body)
    legacy = request.model_dump(mode="json", exclude={"idempotency_key"})
    legacy["filter_config"]["required"].pop("exam_point_ids")
    expected = hashlib.sha256(json.dumps(
        legacy, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    assert request_fingerprint(request) == expected
    with_points = deepcopy(body)
    with_points["filter_config"]["required"]["exam_point_ids"] = [str(scope["points"][0].id)]
    assert request_fingerprint(AssignmentCreateRequest.model_validate(with_points)) != expected
