"""Curriculum tree and teacher-managed exam points."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, defer

from app.core.config import get_settings
from app.core.database import get_db
from app.models import ExamPoint, KnowledgePoint, Question
from app.services import question_relabel
from app.services.exam_point_catalog import catalog_points, chapter_key, knowledge_point_key
from app.services.knowledge_catalog import load_catalog
from app.services.teaching_access import TeachingPrincipal, authorize


router = APIRouter(prefix="/exam-points", tags=["exam-points"], dependencies=[Depends(authorize)])


@router.get("/relabel-jobs/latest")
def latest_relabel_job(db: Session = Depends(get_db)) -> dict:
    job = question_relabel.latest(db)
    return {"configured": question_relabel.configured(),
            "default_budget_cny": get_settings().question_relabel_default_budget_cny,
            "max_budget_cny": question_relabel.MAX_TEACHER_BUDGET_CNY,
            "job": {**question_relabel.serialize(job),
                    "pending_review_count": question_relabel.pending_review_count(db, job.id)} if job else None}


@router.get("/relabel-jobs")
def list_relabel_jobs(page: int = Query(1, ge=1),
                      page_size: int = Query(20, ge=1, le=100),
                      db: Session = Depends(get_db)) -> dict:
    return question_relabel.list_jobs(db, page=page, page_size=page_size)


class RelabelBudgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget_cny: float | None = Field(default=None, ge=0.1,
                                     le=question_relabel.MAX_TEACHER_BUDGET_CNY,
                                     allow_inf_nan=False)
    acknowledge_unpriced_calls: bool = False
    supersede_job_id: uuid.UUID | None = None


@router.post("/relabel-jobs", status_code=202)
def start_relabel_job(request: RelabelBudgetInput, db: Session = Depends(get_db),
                      principal: TeachingPrincipal | None = Depends(authorize)) -> dict:
    job = question_relabel.start(db, principal.username if principal else "本地开发",
                                 request.budget_cny, request.supersede_job_id)
    return question_relabel.serialize(job)


@router.get("/relabel-jobs/{job_id}")
def get_relabel_job(job_id: uuid.UUID, db: Session = Depends(get_db)) -> dict:
    job = db.scalar(select(question_relabel.QuestionRelabelJob).options(
        defer(question_relabel.QuestionRelabelJob.catalog),
        defer(question_relabel.QuestionRelabelJob.questions)).where(
        question_relabel.QuestionRelabelJob.id == job_id))
    if job is None:
        raise HTTPException(404, "任务不存在")
    return question_relabel.serialize(job, is_latest=question_relabel.latest(db).id == job_id)


@router.get("/relabel-jobs/{job_id}/results")
def get_relabel_results(job_id: uuid.UUID, suggestion: str = Query("all"),
                        readiness: str = Query("all"),
                        comparison: str = Query("all"),
                        status: str = Query("all"),
                        reviewable: bool = Query(False),
                        draft: str = Query("all"),
                        page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                        db: Session = Depends(get_db),
                        principal: TeachingPrincipal | None = Depends(authorize)) -> dict:
    return question_relabel.list_results(
        db, job_id, suggestion=suggestion, readiness=readiness,
        comparison=comparison, status=status, reviewable=reviewable,
        reviewer_key=str(principal.id) if principal else "local-dev", draft_filter=draft,
        page=page, page_size=page_size)


class RelabelDraftSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gradeIndex: int | None = Field(default=None, ge=0)
    chapterIndex: int | None = Field(default=None, ge=0)
    sectionIndex: int | None = Field(default=None, ge=0)
    knowledgeKey: str | None = Field(default=None, max_length=160)
    examPointId: uuid.UUID | None = None


class RelabelReviewDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selection: RelabelDraftSelection = Field(default_factory=RelabelDraftSelection)
    decision: Literal["ai", "current", "manual", "deferred"] | None = None
    expected_review_revision: int = Field(ge=0)


@router.put("/relabel-jobs/{job_id}/drafts/{question_id}")
def save_relabel_review_draft(job_id: uuid.UUID, question_id: uuid.UUID,
                              request: RelabelReviewDraftInput,
                              db: Session = Depends(get_db),
                              principal: TeachingPrincipal | None = Depends(authorize)) -> dict:
    return question_relabel.save_review_draft(
        db, job_id, question_id,
        str(principal.id) if principal else "local-dev",
        selection=request.selection.model_dump(mode="json", exclude_none=True),
        decision=request.decision,
        expected_review_revision=request.expected_review_revision)


class RelabelConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exam_point_id: uuid.UUID
    expected_review_revision: int = Field(ge=0)


class RelabelBatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question_id: uuid.UUID
    exam_point_id: uuid.UUID
    expected_review_revision: int = Field(ge=0)


class RelabelBatchConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[RelabelBatchItem] = Field(min_length=1, max_length=100)


@router.post("/relabel-jobs/{job_id}/confirm-batch")
def confirm_relabel_batch(job_id: uuid.UUID, request: RelabelBatchConfirmInput,
                          db: Session = Depends(get_db),
                          principal: TeachingPrincipal | None = Depends(authorize)) -> dict:
    return question_relabel.confirm_batch(
        db, job_id,
        [(item.question_id, item.exam_point_id, item.expected_review_revision) for item in request.items],
        principal.username if principal else "本地开发")


@router.post("/relabel-jobs/{job_id}/results/{question_id}/confirm")
def confirm_relabel_result(job_id: uuid.UUID, question_id: uuid.UUID,
                           request: RelabelConfirmInput, db: Session = Depends(get_db),
                           principal: TeachingPrincipal | None = Depends(authorize)) -> dict:
    return question_relabel.confirm_result(
        db, job_id, question_id, request.exam_point_id, request.expected_review_revision,
        principal.username if principal else "本地开发")


@router.post("/relabel-jobs/{job_id}/resume", status_code=202)
def resume_relabel_job(job_id: uuid.UUID, request: RelabelBudgetInput,
                       db: Session = Depends(get_db)) -> dict:
    return question_relabel.serialize(question_relabel.resume(
        db, job_id, request.budget_cny, request.acknowledge_unpriced_calls))


@router.post("/relabel-jobs/{job_id}/rerun-changed", status_code=202)
def rerun_changed_relabel_results(job_id: uuid.UUID, request: RelabelBudgetInput,
                                  db: Session = Depends(get_db)) -> dict:
    result = question_relabel.rerun_changed(
        db, job_id, request.budget_cny, request.acknowledge_unpriced_calls)
    return {**question_relabel.serialize(result["job"]),
            "rerun_count": result["rerun_count"],
            "removed_count": result["removed_count"]}


class ExamPointInput(BaseModel):
    knowledge_point_key: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("考点名称不能为空")
        return value


class ExamPointRename(BaseModel):
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("考点名称不能为空")
        return value


def _serialize(point: ExamPoint, count: int = 0) -> dict:
    return {"id": point.id, "knowledge_point_key": point.knowledge_point_key,
            "name": point.name, "is_default": point.is_default, "sort_order": point.sort_order,
            "question_count": count}


def _question_counts(db: Session, points: list[ExamPoint]) -> dict[uuid.UUID, int]:
    counts = dict(db.execute(
        select(Question.exam_point_id, func.count(Question.id))
        .where(Question.exam_point_id.is_not(None), Question.archived_at.is_(None))
        .group_by(Question.exam_point_id)
    ).all())
    implicit = dict(db.execute(
        select(KnowledgePoint.code, func.count(Question.id))
        .join(Question, Question.main_knowledge_point_id == KnowledgePoint.id)
        .where(Question.exam_point_id.is_(None), Question.archived_at.is_(None))
        .group_by(KnowledgePoint.code)
    ).all())
    for point in points:
        if point.is_default:
            counts[point.id] = counts.get(point.id, 0) + implicit.get(point.knowledge_point_key, 0)
    return counts


def _lock_names(db: Session) -> None:
    # Serialize create/rename so two teachers cannot pass the global name check together.
    db.execute(text("SELECT pg_advisory_xact_lock(530053)"))


def _check_unique_name(db: Session, name: str, exclude_id: uuid.UUID | None = None) -> None:
    query = select(ExamPoint.id).where(func.lower(ExamPoint.name) == name.lower())
    if exclude_id:
        query = query.where(ExamPoint.id != exclude_id)
    if db.scalar(query.limit(1)):
        raise HTTPException(status_code=409, detail="该名称已用于其他考点，请换一个名称")


def _get_point(db: Session, point_id: uuid.UUID) -> ExamPoint:
    point = db.get(ExamPoint, point_id)
    if point is None:
        raise HTTPException(status_code=404, detail="考点不存在")
    return point


@router.get("/tree")
def get_tree(db: Session = Depends(get_db)) -> dict:
    points = list(db.scalars(select(ExamPoint).order_by(ExamPoint.sort_order, ExamPoint.created_at)))
    grouped: dict[str, list[ExamPoint]] = {}
    for point in points:
        grouped.setdefault(point.knowledge_point_key, []).append(point)
    counts = _question_counts(db, points)
    catalog = load_catalog()
    grades: dict[str, dict] = {}
    for chapter in catalog["chapters"]:
        grade = grades.setdefault(chapter["grade"], {"name": chapter["grade"], "chapters": []})
        chapter_out = {"code": chapter_key(chapter), "name": chapter["name"], "sections": []}
        sections = {name: {"name": name, "knowledge_points": []} for name in chapter["sections"]}
        for item in chapter["knowledge_points"]:
            key = knowledge_point_key(chapter, item)
            sections[item["section"]]["knowledge_points"].append({
                "key": key, "name": item["name"],
                "exam_points": [_serialize(p, counts.get(p.id, 0)) for p in grouped.get(key, [])],
            })
        chapter_out["sections"] = list(sections.values())
        grade["chapters"].append(chapter_out)
    return {"grades": list(grades.values())}


@router.get("/knowledge/{knowledge_point_key:path}")
def get_for_knowledge_point(knowledge_point_key: str, db: Session = Depends(get_db)) -> list[dict]:
    if knowledge_point_key not in {key for key, _, _ in catalog_points()}:
        raise HTTPException(status_code=404, detail="知识点不在目录中")
    points = list(db.scalars(select(ExamPoint).where(ExamPoint.knowledge_point_key == knowledge_point_key)
                             .order_by(ExamPoint.sort_order, ExamPoint.created_at)))
    counts = _question_counts(db, points)
    return [_serialize(point, counts.get(point.id, 0)) for point in points]


@router.post("", status_code=201)
def create_exam_point(request: ExamPointInput, db: Session = Depends(get_db)) -> dict:
    if request.knowledge_point_key not in {key for key, _, _ in catalog_points()}:
        raise HTTPException(status_code=404, detail="知识点不在目录中")
    _lock_names(db)
    _check_unique_name(db, request.name)
    next_order = db.scalar(select(func.max(ExamPoint.sort_order)).where(
        ExamPoint.knowledge_point_key == request.knowledge_point_key))
    point = ExamPoint(knowledge_point_key=request.knowledge_point_key, name=request.name,
                      is_default=False, sort_order=(next_order or 0) + 1)
    db.add(point)
    db.flush()
    return _serialize(point)


@router.put("/{point_id}")
def rename_exam_point(point_id: uuid.UUID, request: ExamPointRename, db: Session = Depends(get_db)) -> dict:
    _lock_names(db)
    point = _get_point(db, point_id)
    counts = _question_counts(db, [point])
    if point.name != request.name:
        _check_unique_name(db, request.name, point.id)
        point.name = request.name
        db.flush()
    return _serialize(point, counts.get(point.id, 0))


@router.delete("/{point_id}", status_code=204)
def delete_exam_point(point_id: uuid.UUID, db: Session = Depends(get_db)) -> Response:
    _lock_names(db)
    point = _get_point(db, point_id)
    siblings = list(db.scalars(select(ExamPoint).where(
        ExamPoint.knowledge_point_key == point.knowledge_point_key)
        .order_by(ExamPoint.sort_order, ExamPoint.created_at).with_for_update()))
    if len(siblings) <= 1:
        raise HTTPException(status_code=409, detail="每个知识点至少要保留一个考点")
    counts = _question_counts(db, [point])
    if counts.get(point.id, 0):
        raise HTTPException(status_code=409, detail=f"已有 {counts[point.id]} 道题属于此考点，请先调整题目考点，再删除")
    if point.is_default:
        replacement = next(p for p in siblings if p.id != point.id)
        point.is_default = False
        db.flush()
        replacement.is_default = True
    db.delete(point)
    db.flush()
    return Response(status_code=204)
