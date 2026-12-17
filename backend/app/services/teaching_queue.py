"""Short, database-wide model admission and teacher-fair task selection.

The dispatch lock is released when a worker commits its claim, before HTTP.
Running leases provide shared capacity across processes; existing call records
provide rotation history, so no in-memory teacher queue or migration is needed.
"""
from datetime import timedelta

from sqlalchemy import and_, case, func, literal, or_, select, union_all

from app.core.config import get_settings
from app.services.account_tasks import active_owner
from app.models import (
    AnswerCardArtifact, AnswerIdentityCall, AnswerPageCollection, AnswerUploadBatch,
    AnswerUploadImage, AssessmentCall, AssessmentInput, AssessmentTask, Assignment,
    PaperInstance, PaperInstanceItem, VisionPageCall, VisionPageTask,
)


def _source(lane):
    assignment, paper = Assignment.__table__, PaperInstance.__table__
    if lane == "identity":
        task, call, batch = AnswerUploadImage.__table__, AnswerIdentityCall.__table__, AnswerUploadBatch.__table__
        parents = task.join(batch, task.c.batch_id == batch.c.id).join(assignment, batch.c.assignment_id == assignment.c.id)
        call_parent = call.c.image_id
    elif lane == "page":
        task, call = VisionPageTask.__table__, VisionPageCall.__table__
        collection, artifact = AnswerPageCollection.__table__, AnswerCardArtifact.__table__
        parents = task.join(collection, task.c.collection_id == collection.c.id).join(
            artifact, collection.c.artifact_id == artifact.c.id).join(paper, artifact.c.paper_instance_id == paper.c.id).join(
            assignment, paper.c.assignment_id == assignment.c.id)
        call_parent = call.c.task_id
    else:
        task, call = AssessmentTask.__table__, AssessmentCall.__table__
        inputs, item = AssessmentInput.__table__, PaperInstanceItem.__table__
        parents = task.join(inputs, task.c.input_id == inputs.c.id).join(
            item, inputs.c.paper_instance_item_id == item.c.id).join(paper, item.c.paper_instance_id == paper.c.id).join(
            assignment, paper.c.assignment_id == assignment.c.id)
        call_parent = call.c.task_id
    return task, call, parents, call_parent


def _call_rows(lane, current):
    task, call, parents, call_parent = _source(lane)
    settings = get_settings()
    # Both provider timeout settings are bounded by 120 seconds. Cancellation
    # clears a task's lease, so retain a conservative window even if the next
    # deployment shortens the configured lease while an old request is in HTTP.
    lease_seconds = max(120, settings.stage6_lease_seconds if lane == "text" else settings.stage6_vision_lease_seconds)
    # A cancelled request may still be in HTTP. Keep its slot until finish or
    # the conservative timeout window instead of admitting extra calls on cancel.
    active = and_(call.c.status == "running", or_(
        and_(task.c.lease_token == call.c.lease_token, task.c.lease_until > current),
        and_(task.c.status != "running", call.c.started_at > current - timedelta(seconds=lease_seconds)),
    ))
    return select(Assignment.__table__.c.teacher_id.label("owner_id"), call.c.started_at.label("dispatched_at"),
        case((active, 1), else_=0).label("active")).select_from(parents.join(call, call_parent == task.c.id))


def next_candidate(db, lane, current):
    """Return one task ID, or pause when shared/teacher capacity is occupied."""
    if lane not in {"identity", "page", "text"}:
        raise ValueError("Unknown teaching model lane")
    settings = get_settings()
    visual = lane != "text"
    # All visual claims (identity and extraction) share one lock and one cap.
    # This lock never spans a provider invocation or a grading transaction.
    db.execute(select(func.pg_advisory_xact_lock(60064026 if visual else 60065026)))
    rows = union_all(_call_rows("identity", current), _call_rows("page", current)).subquery() if visual else _call_rows("text", current).subquery()
    statistics = {row.owner_id: row for row in db.execute(select(rows.c.owner_id,
        func.sum(rows.c.active).label("active"), func.max(rows.c.dispatched_at).label("last_dispatch"))
        .group_by(rows.c.owner_id))}
    capacity = settings.stage6_vision_concurrency if visual else settings.stage6_text_concurrency
    if sum(row.active for row in statistics.values()) >= capacity:
        return None
    task, _, parents, _ = _source(lane)
    eligible = or_(task.c.status == "queued", and_(task.c.status == "running", task.c.lease_until <= current))
    query = select(task.c.id.label("task_id"), Assignment.__table__.c.teacher_id.label("owner_id"),
        task.c.created_at.label("created_at"),
        (task.c.file_index if lane == "identity" else literal(0)).label("sequence")).select_from(parents).where(
            eligible, or_(task.c.next_attempt_at.is_(None), task.c.next_attempt_at <= current),
            active_owner(Assignment.__table__.c.teacher_id))
    if lane == "identity":
        query = query.where(AnswerUploadBatch.__table__.c.status.in_(["queued", "running"]))
    candidates = query.subquery()
    ranked = select(candidates, func.row_number().over(partition_by=candidates.c.owner_id,
        order_by=(candidates.c.created_at, candidates.c.sequence, candidates.c.task_id)).label("owner_rank")).subquery()
    choices = list(db.execute(select(ranked.c.task_id, ranked.c.owner_id, ranked.c.created_at).where(ranked.c.owner_rank == 1)))
    choices = [row for row in choices if row.owner_id not in statistics
        or statistics[row.owner_id].active < settings.stage6_per_teacher_concurrency]
    if not choices:
        return None

    def priority(row):
        previous = statistics.get(row.owner_id)
        # Prefer teachers with fewer active calls, then least recently served.
        # NULL historical ownership is one shared legacy bucket.
        return (previous.active if previous else 0, previous is not None,
                previous.last_dispatch if previous else current, row.created_at, str(row.task_id))

    return min(choices, key=priority).task_id
