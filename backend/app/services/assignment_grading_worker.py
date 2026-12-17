"""Short DB-only orchestration; existing vision/text workers own all HTTP."""
from datetime import timedelta

from sqlalchemy import select

from app.core.config import get_settings, stage6_runtime_enabled
from app.core.database import SessionLocal
from app.models import AssignmentGradingJob, AssignmentGradingRun, Assignment
from app.services.account_tasks import active_owner
from app.services import assignment_grading as service
from app.services.assessment import AssessmentProblem, now


def process_one(session_factory=SessionLocal):
    if not stage6_runtime_enabled():
        return False
    # Reconcile committed photo fixes independently of browser polling. Commit
    # these short locks before claiming a student job from any teacher's queue.
    with session_factory.begin() as db:
        resumed = service.resume_ready_photo_jobs(db)
    run_id = None
    with session_factory.begin() as db:
        job = db.scalar(select(AssignmentGradingJob).join(AssignmentGradingRun,
            AssignmentGradingRun.id == AssignmentGradingJob.run_id)
            .join(Assignment, Assignment.id == AssignmentGradingRun.assignment_id)
            .where(AssignmentGradingJob.status.in_(service.ACTIVE), AssignmentGradingJob.next_poll_at <= now(),
                   active_owner(Assignment.teacher_id),
                   AssignmentGradingRun.status.in_(["queued", "running"]))
            .order_by(AssignmentGradingJob.next_poll_at, AssignmentGradingJob.created_at, AssignmentGradingJob.id)
            .with_for_update(skip_locked=True, of=AssignmentGradingJob).limit(1))
        if job:
            run_id = job.run_id
            run = db.get(AssignmentGradingRun, run_id)
            try:
                with db.begin_nested():
                    service.advance(db, job, run)
                    job.next_poll_at = now() + timedelta(seconds=2)
                    db.flush()
            except AssessmentProblem as exc:
                service._terminal(job, "needs_attention", exc.code, str(exc)[:500])
            except Exception as exc:
                # Do not persist provider payloads, answers or SQL exception text.
                service._terminal(job, "failed", "GRADING_INTERNAL_ERROR", "后台批改异常，请重试或联系项目维护人员")
                service._event(job, "internal_error", error_type=type(exc).__name__)
        else:
            # Recover a crash between committing the last student and updating
            # its run. GET never starts work or writes grades.
            run_id = db.scalar(select(AssignmentGradingRun.id).where(AssignmentGradingRun.status.in_(["queued", "running"]),
                ~select(AssignmentGradingJob.id).where(AssignmentGradingJob.run_id == AssignmentGradingRun.id,
                    AssignmentGradingJob.status.in_(service.ACTIVE)).exists()).limit(1))
    if run_id:
        with session_factory.begin() as db:
            service.update_run(db, run_id)
    return resumed or run_id is not None
