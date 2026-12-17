"""Database-coordinated PDF worker. Browser work never holds a DB connection."""
from datetime import timedelta
import logging
import re
from pathlib import Path
from uuid import uuid4

from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import AssignmentExportJob as Job
from app.services import assignment_export as renderer
from app.services import assignment_export_jobs as queue
from app.services.account_tasks import active_owner
from app.services.assessment import AssessmentProblem, now

logger = logging.getLogger(__name__)


def claim(factory=SessionLocal):
    settings = get_settings()
    with factory() as db:
        db.execute(select(func.pg_advisory_xact_lock(queue.LOCK)))
        for job in db.scalars(select(Job).where(Job.status.in_(queue.RUNNING), Job.lease_until <= now()).with_for_update()):
            job.status = 'queued' if job.attempt_count < settings.assignment_export_max_attempts else 'failed'
            job.lease_token = job.lease_until = None
            job.completed_count = 0
            job.completed_at = now() if job.status == 'failed' else None
            job.error_code, job.error_message = 'worker_interrupted', '生成任务中断，正在重新排队' if job.status == 'queued' else '生成任务多次中断，请重新导出'
        db.execute(update(Job).where(Job.status == 'cancelled', Job.lease_until <= now())
            .values(lease_token=None, lease_until=None))
        db.flush()
        running = list(db.scalars(select(Job).where(Job.status.in_((*queue.RUNNING, 'cancelled')), Job.lease_until > now())))
        if len(running) >= settings.assignment_export_concurrency:
            db.commit()
            return None
        # At most one running class per teacher when capacity is raised to two.
        query = select(Job).where(Job.status == 'queued', active_owner(Job.teacher_id))
        for running_job in running:
            if running_job.teacher_id is None:
                query = query.where(Job.teacher_id.is_not(None))
            else:
                query = query.where(Job.teacher_id.is_(None) | (Job.teacher_id != running_job.teacher_id))
        job = db.scalar(query.order_by(Job.created_at, Job.id).with_for_update(skip_locked=True).limit(1))
        if job is None:
            db.commit()
            return None
        job.status, job.lease_token = 'preparing', uuid4()
        job.lease_until = now() + timedelta(seconds=settings.assignment_export_lease_seconds)
        job.attempt_count += 1
        job.completed_count = 0
        job.started_at = now()
        job.error_code = job.error_message = None
        result = (job.id, job.lease_token)
        db.commit()
        return result


def owned(db, job_id, token):
    return db.scalar(select(Job).where(Job.id == job_id, Job.lease_token == token,
        Job.status.in_(queue.RUNNING), Job.lease_until > now()).with_for_update())


def renew(factory, job_id, token, stop=None, phase=None, completed=None):
    if stop is not None and stop.is_set():
        return False
    with factory() as db:
        values = {'lease_until': now() + timedelta(seconds=get_settings().assignment_export_lease_seconds)}
        if phase:
            values.update(status=phase, completed_count=completed)
        count = db.execute(update(Job).where(Job.id == job_id, Job.lease_token == token,
            Job.status.in_(queue.RUNNING), Job.lease_until > now()).values(**values)).rowcount
        db.commit()
        return bool(count)


def process_one(factory=SessionLocal, *, render=None, stop=None):
    if stop is not None and stop.is_set():
        return False
    claimed = claim(factory)
    if not claimed:
        return False
    job_id, token = claimed
    path = destination = None
    try:
        with factory() as db:
            job = owned(db, job_id, token)
            if job is None:
                return True
            if not queue.worker_owner_valid(db, job) or not queue.is_current(db, job):
                job.status, job.error_code, job.error_message = 'stale', 'input_changed', '试卷或学生状态已变化，请刷新后重新导出'
                job.completed_at, job.lease_token, job.lease_until = now(), None, None
                db.commit()
                return True
            kind = queue.job_kind(job)
            filename, bundles = renderer.prepare_export(db, job.assignment_id, export_kind=kind)
            # Answer-card identities are committed before Chromium starts.
            db.commit()
        directory = get_settings().assignment_export_dir
        directory.mkdir(parents=True, exist_ok=True)
        def heartbeat():
            return renew(factory, job_id, token, stop)
        def progress(phase, completed):
            if not renew(factory, job_id, token, stop, phase, completed):
                raise renderer.ExportInterrupted()
        if not heartbeat():
            raise renderer.ExportInterrupted()
        render_file = render or (renderer.render_pdf if kind == 'required' else renderer.render_zip)
        path = render_file(bundles, directory=directory, progress=progress, heartbeat=heartbeat)
        with factory() as db:
            job = owned(db, job_id, token)
            if job is None:
                return True  # A cancelled/expired attempt must never publish.
            if not queue.worker_owner_valid(db, job) or not queue.is_current(db, job):
                job.status, job.error_code, job.error_message = 'stale', 'input_changed', '导出期间试卷或学生状态已变化，请重新导出'
            else:
                extension, _ = renderer.export_format(kind)
                key = f'{job_id}-{token}{extension}'
                destination = queue.result_path(key)
                Path(path).replace(destination)
                path = None
                job.status, job.storage_key, job.filename = 'completed', key, filename
                job.completed_count = job.total_count
                job.expires_at = now() + timedelta(hours=get_settings().assignment_export_retention_hours)
            job.completed_at, job.lease_token, job.lease_until = now(), None, None
            db.commit()
            destination = None  # Now referenced by the committed job.
        logger.info('assignment export completed job=%s', job_id)
    except Exception as exc:
        # Never log raw SQL/browser exception text, which can contain snapshots.
        logger.warning('assignment export attempt failed job=%s kind=%s', job_id, type(exc).__name__)
        with factory() as db:
            job = owned(db, job_id, token)
            if job:
                stale = isinstance(exc, (renderer.PaperConflict, LookupError, ValueError))
                invalid_card = isinstance(exc, AssessmentProblem)
                retry = not stale and not invalid_card and job.attempt_count < get_settings().assignment_export_max_attempts
                job.status = 'stale' if stale else 'queued' if retry else 'failed'
                job.error_code = 'input_changed' if stale else 'answer_card_invalid' if invalid_card else 'generation_failed'
                job.error_message = (str(exc)[:500] if isinstance(exc, (renderer.ExportUnavailable, renderer.PaperConflict))
                    else '导出未完成，请检查打印服务后重试')
                if invalid_card:
                    job.error_message = '答题卡生成失败，请核对题目作答空位、参考答案结构和答题卡功能配置后重试'
                job.completed_count = 0
                job.completed_at = None if retry else now()
                job.lease_token = job.lease_until = None
                db.commit()
    finally:
        for orphan in (path, destination):
            if orphan is not None:
                Path(orphan).unlink(missing_ok=True)
        # render_zip has now closed Chromium; cancelled work may release its
        # physical slot. A different/renewed lease can never be cleared here.
        with factory() as db:
            db.execute(update(Job).where(Job.id == job_id, Job.lease_token == token, Job.status == 'cancelled')
                .values(lease_token=None, lease_until=None))
            db.commit()
    return True


def cleanup(factory=SessionLocal):
    """Keep scores/cards/photos intact; remove only this queue's expired ZIPs."""
    removed = 0
    with factory() as db:
        for job in db.scalars(select(Job).where(Job.status == 'completed', Job.expires_at <= now()).with_for_update(skip_locked=True)):
            try:
                if job.storage_key:
                    queue.result_path(job.storage_key).unlink(missing_ok=True)
            except OSError:
                continue  # Windows may keep a currently downloading file open.
            job.status, job.storage_key = 'expired', None
            removed += 1
        db.commit()
        referenced = set(db.scalars(select(Job.storage_key).where(Job.storage_key.is_not(None))))
        db.commit()
    root = get_settings().assignment_export_dir
    grace = max(3600, get_settings().print_export_timeout_seconds + get_settings().assignment_export_lease_seconds)
    cutoff = now().timestamp() - grace
    if root.is_dir():
        for path in root.iterdir():
            if path.name in referenced or not (path.name.startswith('math-assignment-') and path.suffix == '.tmp'
                    or re.fullmatch(r'[0-9a-f-]{36}-[0-9a-f-]{36}\.(?:zip|pdf)', path.name)):
                continue
            try:
                if path.is_file() and not path.is_symlink() and path.stat().st_mtime < cutoff:
                    queue.result_path(path.name).unlink(missing_ok=True)
                    removed += 1
            except OSError:
                logger.warning('assignment export orphan cleanup deferred')
    return removed
