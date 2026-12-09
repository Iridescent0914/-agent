"""Weekly photo-byte reclamation with a shared, transactional checkpoint."""
import logging
from datetime import timedelta

from sqlalchemy import exists, select, text

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import AnswerPageImage, AnswerUploadImage, MaintenanceJob
from app.services import answer_image_policy as image_policy
from app.services.answer_pages import purge_expired_page_images
from app.services.answer_uploads import purge_expired_upload_images
from app.services.assessment import now

JOB_NAME = "answer_card_images"
LOCK_KEY = 612092026
logger = logging.getLogger(__name__)


def policy():
    settings = get_settings()
    return {"retention_days": settings.answer_card_retention_days,
            "interval_days": settings.answer_card_cleanup_interval_days}


def status(db):
    row = db.get(MaintenanceJob, JOB_NAME)
    return {"enabled": get_settings().answer_card_cleanup_enabled, **policy(),
            "last_completed_at": row.last_completed_at if row else None,
            "next_run_at": row.next_run_at if row else None}


def run_due_cleanup(*, as_of=None, session_factory=SessionLocal):
    if not get_settings().answer_card_cleanup_enabled:
        return {"status": "disabled"}
    current, configured = as_of or now(), policy()
    with session_factory.begin() as db:
        # Shared across processes/replicas; no HTTP calls occur in this job.
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": LOCK_KEY}):
            return {"status": "busy"}
        row = db.get(MaintenanceJob, JOB_NAME)
        if row and row.policy == configured and row.next_run_at > current:
            return {"status": "not_due", "next_run_at": row.next_run_at}
        # Bulk finalization may acquire paper/collection locks. Complete it
        # before taking collection-only purge locks, preserving that lock order.
        uploads = purge_expired_upload_images(db, current=current)
        pages = purge_expired_page_images(db, current=current)
        pending = any(db.scalar(select(exists().where(
            model.purged_at.is_(None), image_policy.sql_deadline(model) <= current)))
            for model in (AnswerPageImage, AnswerUploadImage))
        # A locked collection or in-flight request is retried on the next
        # maintenance tick, rather than retaining its bytes another full week.
        delay = (timedelta(seconds=max(60, get_settings().maintenance_interval_seconds))
                 if pending else timedelta(days=configured["interval_days"]))
        report = {"status": "pending" if pending else "completed",
                  "answer_page_images": pages, "answer_upload_images": uploads}
        if row is None:
            row = MaintenanceJob(name=JOB_NAME)
            db.add(row)
        row.policy, row.last_result = configured, report
        next_run_at = row.next_run_at = current + delay
        if not pending:
            row.last_completed_at = current
        db.flush()
    logger.info("answer card photo cleanup: %s; pages=%s uploads=%s next=%s",
                report["status"], pages, uploads, next_run_at.isoformat())
    return {**report, "next_run_at": next_run_at}


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="查看答题卡图片清理状态，或补跑已到期的清理任务")
    parser.add_argument("--run-due", action="store_true", help="仅在到期时执行清理，不提前删除图片")
    args = parser.parse_args()
    if args.run_due:
        print(json.dumps(run_due_cleanup(), ensure_ascii=False, default=str))
    else:
        with SessionLocal() as db:
            print(json.dumps(status(db), ensure_ascii=False, default=str))
