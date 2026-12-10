"""Explicit, read-only cross-teacher views. Never relax teaching ORM scope."""
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.api.routes.admin_invitations import administrator
from app.core.database import get_db
from app.models import (
    Assignment, AuthSecurityEvent, ImportTeacher, ImportTeacherSession,
    Question, QuestionImportBatch, QuestionImportItem, SchoolClass, Student, BusinessAuditEvent,
)
from app.services.auth_protection import digest
from app.services.import_teacher_auth import _valid_session_conditions, session_now


def no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/admin/overview", tags=["admin-overview"],
                   dependencies=[Depends(administrator), Depends(no_store)])


def page_result(db, statement, page, page_size):
    total = db.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    items = [dict(row) for row in db.execute(statement.offset((page - 1) * page_size).limit(page_size)).mappings()]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def owner_filter(statement, column, teacher_id, legacy_only):
    if teacher_id and legacy_only:
        raise HTTPException(422, "教师筛选与未归属筛选不能同时使用")
    if legacy_only:
        return statement.where(column.is_(None))
    return statement.where(column == teacher_id) if teacher_id else statement


@router.get("/accounts")
def accounts(db: Session = Depends(get_db), keyword: str = Query("", max_length=80),
             active: bool | None = None, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    sessions = select(ImportTeacherSession.teacher_id,
        func.count().label("active_sessions")).join(ImportTeacher, ImportTeacher.id == ImportTeacherSession.teacher_id).where(
        *_valid_session_conditions(session_now()), ImportTeacherSession.auth_version == ImportTeacher.auth_version,
        ImportTeacher.is_active.is_(True), ImportTeacher.password_reset_required.is_(False)).group_by(
        ImportTeacherSession.teacher_id).subquery()
    logins = select(AuthSecurityEvent.teacher_id,
        func.max(AuthSecurityEvent.occurred_at).label("last_login_at")).where(
        AuthSecurityEvent.action == "login", AuthSecurityEvent.outcome == "success").group_by(
        AuthSecurityEvent.teacher_id).subquery()
    statement = select(ImportTeacher.id, ImportTeacher.username, ImportTeacher.is_admin,
        ImportTeacher.is_active, ImportTeacher.password_reset_required, ImportTeacher.created_at, logins.c.last_login_at,
        func.coalesce(sessions.c.active_sessions, 0).label("active_sessions")).outerjoin(
        sessions, sessions.c.teacher_id == ImportTeacher.id).outerjoin(
        logins, logins.c.teacher_id == ImportTeacher.id)
    if keyword.strip():
        statement = statement.where(ImportTeacher.username.contains(keyword.strip().lower(), autoescape=True))
    if active is not None:
        statement = statement.where(ImportTeacher.is_active.is_(active))
    # Disabled accounts cannot use even unexpired session rows.
    result = page_result(db, statement.order_by(ImportTeacher.created_at.desc(), ImportTeacher.id), page, page_size)
    for row in result["items"]:
        if not row["is_active"]:
            row["active_sessions"] = 0
    return result


@router.get("/classes")
def classes(db: Session = Depends(get_db), teacher_id: UUID | None = None, legacy_only: bool = False,
            page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    # Core tables are deliberately confined to this administrator-only read route.
    c, s, a, t = (model.__table__ for model in (SchoolClass, Student, Assignment, ImportTeacher))
    students = select(s.c.class_id, func.count().label("student_count")).where(
        s.c.archived_at.is_(None)).group_by(s.c.class_id).subquery()
    assignments = select(a.c.class_id, func.count().label("assignment_count")).group_by(a.c.class_id).subquery()
    statement = select(c.c.id, c.c.name, c.c.grade, c.c.school_year, c.c.teacher_id,
        t.c.username.label("teacher_username"),
        func.coalesce(students.c.student_count, 0).label("student_count"),
        func.coalesce(assignments.c.assignment_count, 0).label("assignment_count"), c.c.created_at).select_from(
        c.outerjoin(t, t.c.id == c.c.teacher_id).outerjoin(students, students.c.class_id == c.c.id).outerjoin(
            assignments, assignments.c.class_id == c.c.id))
    statement = owner_filter(statement, c.c.teacher_id, teacher_id, legacy_only)
    return page_result(db, statement.order_by(c.c.created_at.desc(), c.c.id), page, page_size)


@router.get("/imports")
def imports(db: Session = Depends(get_db), teacher_id: UUID | None = None, legacy_only: bool = False,
            status: str | None = Query(None, max_length=40),
            page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    b, i, q, t = (model.__table__ for model in (QuestionImportBatch, QuestionImportItem, Question, ImportTeacher))
    candidates = select(i.c.batch_id, func.count().label("candidate_count")).group_by(i.c.batch_id).subquery()
    questions = select(q.c.import_batch_id, func.count().label("question_count")).where(
        q.c.archived_at.is_(None)).group_by(q.c.import_batch_id).subquery()
    statement = select(b.c.id, b.c.teacher_id, t.c.username.label("teacher_username"),
        b.c.status, b.c.stage, b.c.created_at, b.c.updated_at, b.c.files_purged_at,
        func.coalesce(candidates.c.candidate_count, 0).label("candidate_count"),
        func.coalesce(questions.c.question_count, 0).label("question_count")).select_from(
        b.outerjoin(t, t.c.id == b.c.teacher_id).outerjoin(candidates, candidates.c.batch_id == b.c.id).outerjoin(
            questions, questions.c.import_batch_id == b.c.id))
    statement = owner_filter(statement, b.c.teacher_id, teacher_id, legacy_only)
    if status:
        statement = statement.where(b.c.status == status)
    return page_result(db, statement.order_by(b.c.created_at.desc(), b.c.id), page, page_size)


@router.get("/summary")
def summary(db: Session = Depends(get_db)):
    q, b = Question.__table__, QuestionImportBatch.__table__
    return {
        "question_count": db.scalar(select(func.count()).select_from(q).where(q.c.archived_at.is_(None))),
        "readiness_counts": dict(db.execute(select(q.c.grading_readiness, func.count()).where(
            q.c.archived_at.is_(None)).group_by(q.c.grading_readiness)).all()),
        "import_status_counts": dict(db.execute(select(b.c.status, func.count()).group_by(b.c.status)).all()),
    }


@router.get("/security-events")
def security_events(db: Session = Depends(get_db), teacher_id: UUID | None = None,
                    action: str | None = Query(None, max_length=32), outcome: str | None = Query(None, max_length=32),
                    since: datetime | None = None, until: datetime | None = None,
                    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    if any(value is not None and value.utcoffset() is None for value in (since, until)):
        raise HTTPException(422, "日志时间须包含时区")
    if since and until and since > until:
        raise HTTPException(422, "开始时间不能晚于结束时间")
    e, t = AuthSecurityEvent.__table__, ImportTeacher.__table__
    statement = select(e.c.id, e.c.teacher_id, t.c.username, e.c.action, e.c.outcome, e.c.occurred_at).select_from(
        e.outerjoin(t, t.c.id == e.c.teacher_id))
    if teacher_id:
        teacher = db.get(ImportTeacher, teacher_id)
        # Failed logins have no verified teacher_id, but may refer to this account.
        subject = digest("username:" + teacher.username) if teacher else None
        statement = statement.where(or_(e.c.teacher_id == teacher_id,
            (e.c.teacher_id.is_(None) & (e.c.subject_key == subject))) if subject else e.c.teacher_id == teacher_id)
    if action:
        statement = statement.where(e.c.action == action)
    if outcome:
        statement = statement.where(e.c.outcome == outcome)
    if since:
        statement = statement.where(e.c.occurred_at >= since)
    if until:
        statement = statement.where(e.c.occurred_at <= until)
    return page_result(db, statement.order_by(e.c.occurred_at.desc(), e.c.id), page, page_size)


@router.get("/business-events")
def business_events(db: Session = Depends(get_db), teacher_id: UUID | None = None,
                    action: str | None = Query(None, max_length=160), outcome: str | None = Query(None, max_length=32),
                    object_id: UUID | None = None, since: datetime | None = None, until: datetime | None = None,
                    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
    if any(value is not None and value.utcoffset() is None for value in (since, until)):
        raise HTTPException(422, "日志时间须包含时区")
    if since and until and since > until:
        raise HTTPException(422, "开始时间不能晚于结束时间")
    e = BusinessAuditEvent.__table__
    statement = select(e)
    if teacher_id:
        statement = statement.where(or_(e.c.actor_id == teacher_id, (e.c.object_type == "teacher") & (e.c.object_id == teacher_id)))
    if action:
        statement = statement.where(e.c.action.contains(action, autoescape=True))
    if outcome:
        statement = statement.where(e.c.outcome == outcome)
    if object_id:
        statement = statement.where(e.c.object_id == object_id)
    if since:
        statement = statement.where(e.c.occurred_at >= since)
    if until:
        statement = statement.where(e.c.occurred_at <= until)
    return page_result(db, statement.order_by(e.c.occurred_at.desc(), e.c.id), page, page_size)
