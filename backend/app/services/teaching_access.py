"""Request-scoped teaching authorization; background jobs retain their own sessions.

The API binds a trusted principal before reading any teaching records. All ORM
reads, counts and bulk mutations inherit the same ownership criteria, including
photo/task endpoints. Public questions and private import batches are untouched.
"""
from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from sqlalchemy import event, inspect, or_, select
from sqlalchemy.orm import Session, with_loader_criteria

from app import models
from app.core.config import get_settings
from app.core.database import get_db
from app.services.import_teacher_auth import check_origin, current_teacher, ensure_auth_configuration


@dataclass(frozen=True)
class TeachingPrincipal:
    id: UUID
    username: str
    is_admin: bool


ROOTS = (models.SchoolClass, models.Student, models.Assignment)
# Explicitly list private descendants so new modules cannot silently inherit an
# incorrect ownership path. SQL subqueries use Core tables, avoiding recursion
# when ORM loader criteria are attached to the outer statement.
PARENTS = {
    models.AssignmentExportJob: ("assignment_id", models.Assignment),
    models.PaperInstance: ("assignment_id", models.Assignment),
    models.PaperInstanceItem: ("paper_instance_id", models.PaperInstance),
    models.Submission: ("paper_instance_id", models.PaperInstance),
    models.Attempt: ("student_id", models.Student),
    models.AttemptRevision: ("attempt_id", models.Attempt),
    models.StudentMastery: ("student_id", models.Student),
    models.StudentLiteracyScore: ("student_id", models.Student),
    models.StudentKnowledgeStatus: ("student_id", models.Student),
    models.RecognitionRun: ("paper_instance_id", models.PaperInstance),
    models.RecognitionItem: ("recognition_run_id", models.RecognitionRun),
    models.AnswerCardArtifact: ("paper_instance_id", models.PaperInstance),
    models.AnswerPageCollection: ("artifact_id", models.AnswerCardArtifact),
    models.AnswerPageImage: ("collection_id", models.AnswerPageCollection),
    models.AnswerPageEvent: ("collection_id", models.AnswerPageCollection),
    models.VisionPageTask: ("collection_id", models.AnswerPageCollection),
    models.VisionPageCall: ("task_id", models.VisionPageTask),
    models.AnswerTranscription: ("collection_id", models.AnswerPageCollection),
    models.AnswerTranscriptionRevision: ("transcription_id", models.AnswerTranscription),
    models.PaperRecognitionReview: ("collection_id", models.AnswerPageCollection),
    models.PaperRecognitionReviewRevision: ("review_id", models.PaperRecognitionReview),
    models.AssessmentInput: ("paper_instance_item_id", models.PaperInstanceItem),
    models.AssessmentTask: ("input_id", models.AssessmentInput),
    models.AssessmentCall: ("task_id", models.AssessmentTask),
    models.ModelQualityFeedback: ("paper_instance_item_id", models.PaperInstanceItem),
    models.ModelQualityFeedbackRevision: ("feedback_id", models.ModelQualityFeedback),
    models.AnswerUploadBatch: ("assignment_id", models.Assignment),
    models.AnswerUploadImage: ("batch_id", models.AnswerUploadBatch),
    models.AnswerIdentityCall: ("image_id", models.AnswerUploadImage),
    models.AssignmentGradingRun: ("assignment_id", models.Assignment),
    models.AssignmentGradingJob: ("run_id", models.AssignmentGradingRun),
}


def _criteria(principal):
    criteria, ids = {}, {}
    for model in ROOTS:
        table = model.__table__
        criterion = table.c.teacher_id == principal.id
        if principal.is_admin:
            criterion = or_(criterion, table.c.teacher_id.is_(None))
        criteria[model] = criterion
        ids[model] = select(table.c.id).where(criterion)
    for model, (foreign_key, parent) in PARENTS.items():
        table = model.__table__
        criterion = table.c[foreign_key].in_(ids[parent])
        criteria[model] = criterion
        if "id" in table.c:
            ids[model] = select(table.c.id).where(criterion)
    return criteria


def bind_principal(db, teacher):
    principal = TeachingPrincipal(teacher.id, teacher.username, teacher.is_admin)
    # Session.get() can bypass SQL for objects already in the identity map.
    # Begin the authorized request with a clean map, including overridden test
    # sessions; the principal itself contains only immutable scalar values.
    db.expunge_all()
    db.info["teaching_principal"] = principal
    db.info["teaching_criteria"] = _criteria(principal)
    return principal


def authorize(request: Request, db: Session = Depends(get_db)):
    ensure_auth_configuration()
    if not get_settings().teaching_auth_enabled:
        return None
    check_origin(request)
    try:
        teacher = current_teacher(db, request)
    except HTTPException as exc:
        if exc.status_code == 401:
            raise HTTPException(401, "请先登录教学账号，或重新登录已过期的账号") from None
        raise
    principal = bind_principal(db, teacher)
    request.state.teaching_teacher = principal
    # Check parent resources even for list endpoints that would otherwise
    # return an empty list for a nonexistent/foreign parent.
    resources = {"class_id": models.SchoolClass, "student_id": models.Student,
        "assignment_id": models.Assignment, "paper_id": models.PaperInstance,
        "paper_instance_id": models.PaperInstance, "submission_id": models.Submission,
        "attempt_id": models.Attempt}
    if "/recognition-runs/" in request.url.path:
        resources["run_id"] = models.RecognitionRun
    for key, model in resources.items():
        value = request.path_params.get(key)
        if value is None:
            continue
        try:
            resource_id = UUID(str(value))
        except ValueError:
            continue  # Preserve FastAPI's normal 422 validation.
        if db.scalar(select(model.id).where(model.id == resource_id)) is None:
            raise HTTPException(404, "教学资料不存在")
    return principal


def require_admin(principal: TeachingPrincipal | None = Depends(authorize)):
    # The explicit development/test bypass remains compatible with offline
    # fixtures. Production cannot reach it because authorize fails closed.
    if principal is not None and not principal.is_admin:
        raise HTTPException(403, "此操作需要管理员权限")
    return principal


@event.listens_for(Session, "do_orm_execute")
def _scope_queries(state):
    criteria = state.session.info.get("teaching_criteria")
    if not criteria or state.execution_options.get("teaching_system_budget"):
        return
    if state.is_select or state.is_update or state.is_delete:
        state.statement = state.statement.options(*(
            with_loader_criteria(model, criterion, include_aliases=True, propagate_to_loaders=False)
            for model, criterion in criteria.items()))


@event.listens_for(Session, "before_flush")
def _scope_writes(db, *_):
    principal = db.info.get("teaching_principal")
    if not principal:
        return
    for row in list(db.new) + list(db.dirty) + list(db.deleted):
        model = type(row)
        if model in ROOTS:
            if row in db.new:
                owner = principal.id
                if model in {models.Student, models.Assignment} and row.class_id:
                    parent = db.get(models.SchoolClass, row.class_id)
                    if parent is None:
                        raise HTTPException(404, "班级不存在")
                    owner = parent.teacher_id
                if row.teacher_id is not None and row.teacher_id != owner:
                    raise HTTPException(403, "不能指定其他教师的归属")
                row.teacher_id = owner
            else:
                if inspect(row).attrs.teacher_id.history.has_changes():
                    raise HTTPException(403, "不能通过业务接口修改教师归属")
                if row.teacher_id != principal.id and not (principal.is_admin and row.teacher_id is None):
                    raise HTTPException(404, "教学资料不存在")
            if model is models.Student and row.archived_at is not None:
                row.archived_by = principal.username
        elif model in PARENTS and row in db.new:
            foreign_key, parent = PARENTS[model]
            parent_id = getattr(row, foreign_key)
            if parent_id is None or db.get(parent, parent_id) is None:
                raise HTTPException(404, "关联的教学资料不存在")
        if isinstance(row, models.AttemptRevision) and row in db.new and row.operator_type == "teacher":
            row.operator_id = principal.username
