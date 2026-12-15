"""Offline export queue tests. Real PG connections; no paid model calls."""
from concurrent.futures import ThreadPoolExecutor
import asyncio
from datetime import timedelta
from pathlib import Path
import os
from uuid import UUID, uuid4
from zipfile import ZipFile

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import get_db
from app.main import app
from app.models import Assignment, AssignmentExportJob as Job, ImportTeacher, Student
from app.services import assignment_export_jobs as queue, assignment_export_worker as worker
from app.services import import_teacher_auth as auth
from app.services.assignment_export import ExportUnavailable
from app.services.assessment import AssessmentProblem, now
from app.services.teaching_access import bind_principal
from tests.test_stage6_s1 import context, protected_counts
from tests.test_teaching_queue import parallel, enqueue


def fake_render(bundles, *, directory, progress, heartbeat):
    assert heartbeat()
    progress('rendering', 0)
    path = Path(directory) / ('math-assignment-' + uuid4().hex + '.tmp')
    with ZipFile(path, 'w') as archive:
        for index, bundle in enumerate(bundles):
            archive.writestr(bundle['filename'], b'%PDF-1.7 fixture')
            progress('rendering', index + 1)
        progress('packaging', len(bundles))
    return path


def submit(context):
    db, _, paper, _, _ = context
    view = queue.create(db, paper.assignment_id)
    db.commit()
    return UUID(view['id'])


def test_duplicate_reuse_cancellation_expiry_and_cleanup_preserve_learning_records(context, monkeypatch, tmp_path):
    db, factory, paper, _, _ = context
    monkeypatch.setattr(get_settings(), 'assignment_export_dir', tmp_path)
    before = protected_counts(db)
    first = submit(context)
    assert submit(context) == first
    queue.cancel(db, db.get(Job, first)); db.commit()
    second = submit(context)
    assert second != first
    assert worker.process_one(factory, render=fake_render)
    db.expire_all()
    ready = db.get(Job, second)
    path = queue.result_path(ready.storage_key)
    assert ready.status == 'completed' and ready.completed_count == 1 and path.is_file()
    assert submit(context) == second
    ready.expires_at = now() - timedelta(seconds=1); db.commit()
    assert queue.view(db, ready)['status'] == 'expired'
    # An unrelated file is never touched; an old crashed attempt is cleaned.
    unrelated = tmp_path / 'keep.txt'; unrelated.write_text('keep')
    orphan = tmp_path / 'math-assignment-orphan.tmp'; orphan.write_bytes(b'orphan')
    os.utime(orphan, (0, 0))
    assert worker.cleanup(factory) == 2
    db.expire_all()
    assert db.get(Job, second).status == 'expired' and not path.exists() and not orphan.exists()
    assert unrelated.is_file() and protected_counts(db) == before
    assert submit(context) not in {first, second}


@pytest.mark.parametrize('change', ['withdraw', 'rename', 'archive', 'layout'])
def test_stale_queued_input_never_reaches_browser(context, monkeypatch, change):
    db, factory, paper, _, _ = context
    identifier = submit(context)
    if change == 'withdraw': paper.invalidated_at = now()
    elif change == 'rename': db.get(Assignment, paper.assignment_id).title = 'changed'
    elif change == 'archive': db.get(Student, paper.student_id).archived_at = now()
    else: monkeypatch.setattr(get_settings(), 'stage6_enabled', False)
    db.commit()
    def forbidden(*_, **__): pytest.fail('Stale work must not render')
    assert worker.process_one(factory, render=forbidden)
    db.expire_all()
    assert db.get(Job, identifier).status == 'stale'


def test_change_during_render_does_not_publish_zip(context, monkeypatch, tmp_path):
    db, factory, paper, _, _ = context
    monkeypatch.setattr(get_settings(), 'assignment_export_dir', tmp_path)
    identifier = submit(context)
    def changed(bundles, **kwargs):
        path = fake_render(bundles, **kwargs)
        with factory() as other:
            other.get(Assignment, paper.assignment_id).title = 'changed during export'
            other.commit()
        return path
    assert worker.process_one(factory, render=changed)
    db.expire_all()
    assert db.get(Job, identifier).status == 'stale' and not list(tmp_path.iterdir())


def test_invalid_answer_card_reports_actionable_error_without_automatic_retry(context, monkeypatch):
    db, factory, _, _, _ = context
    identifier = submit(context)
    def invalid(*_, **__): raise AssessmentProblem('PRINT_STRUCTURE_INVALID', 'private detail', 422)
    monkeypatch.setattr('app.services.assignment_export.prepare_export', invalid)
    assert worker.process_one(factory)
    db.expire_all()
    job = db.get(Job, identifier)
    assert job.status == 'failed' and job.attempt_count == 1
    assert '参考答案结构' in job.error_message and 'private detail' not in job.error_message
    assert not worker.process_one(factory)


def test_timeout_recovery_fences_old_worker_and_stops_after_two_attempts(context):
    db, factory, _, _, _ = context
    identifier = submit(context)
    first, token1 = worker.claim(factory)
    assert first == identifier and worker.claim(factory) is None
    db.expire_all(); db.get(Job, first).lease_until = now() - timedelta(seconds=1); db.commit()
    second, token2 = worker.claim(factory)
    assert second == first and token2 != token1
    assert not worker.renew(factory, first, token1)
    assert worker.renew(factory, second, token2)
    db.expire_all(); db.get(Job, first).lease_until = now() - timedelta(seconds=1); db.commit()
    assert worker.claim(factory) is None
    db.expire_all()
    assert db.get(Job, first).status == 'failed' and db.get(Job, first).attempt_count == 2


def test_transient_failure_retries_once_and_cancelled_inflight_cannot_publish(context, monkeypatch, tmp_path):
    db, factory, paper, _, _ = context
    monkeypatch.setattr(get_settings(), 'assignment_export_dir', tmp_path)
    identifier = submit(context)
    def broken(*_, **__): raise ExportUnavailable('打印服务无法访问')
    assert worker.process_one(factory, render=broken)
    db.expire_all(); assert db.get(Job, identifier).status == 'queued'
    assert worker.process_one(factory, render=broken)
    db.expire_all(); assert db.get(Job, identifier).status == 'failed'
    replacement = submit(context)
    def cancelled(bundles, **kwargs):
        path = fake_render(bundles, **kwargs)
        with factory() as other:
            queue.cancel(other, other.get(Job, replacement)); other.commit()
            queue.create(other, paper.assignment_id); other.commit()
        assert not kwargs['heartbeat']()
        assert worker.claim(factory) is None  # Browser has not closed yet.
        return path
    assert worker.process_one(factory, render=cancelled)
    db.expire_all()
    assert db.get(Job, replacement).status == 'cancelled' and not list(tmp_path.iterdir())


def seeded_jobs(factory, count):
    enqueue(factory, count, 'text')
    result = []
    with factory() as db:
        assignments = list(db.scalars(select(Assignment)))
        for assignment in assignments:
            teacher = db.get(ImportTeacher, assignment.teacher_id)
            bind_principal(db, teacher)
            result.append((teacher.id, assignment.id, UUID(queue.create(db, assignment.id)['id'])))
            db.commit()
    return result


def test_thirty_teachers_submit_and_competing_workers_obey_global_capacity(parallel, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), 'assignment_export_dir', tmp_path)
    jobs = seeded_jobs(parallel, 30)
    with ThreadPoolExecutor(max_workers=12) as pool:
        claims = list(pool.map(lambda _: worker.claim(parallel), range(12)))
    claimed = [claim for claim in claims if claim]
    assert len(claimed) == 1
    with parallel() as db:
        assert db.scalar(select(func.count()).select_from(Job).where(Job.status == 'queued')) == 29
        assert len(jobs) == 30
        # Complete this manually claimed lease through recovery, then drain.
        db.get(Job, claimed[0][0]).lease_until = now() - timedelta(seconds=1); db.commit()
    processed = 0
    while worker.process_one(parallel, render=fake_render): processed += 1
    assert processed == 30
    with parallel() as db:
        assert db.scalar(select(func.count()).select_from(Job).where(Job.status == 'completed')) == 30


def test_two_slots_pause_disabled_owners_and_do_not_share_private_jobs(parallel, monkeypatch):
    monkeypatch.setattr(get_settings(), 'assignment_export_concurrency', 2)
    jobs = seeded_jobs(parallel, 3)
    with parallel() as db:
        db.get(ImportTeacher, jobs[0][0]).is_active = False; db.commit()
    first, second = worker.claim(parallel), worker.claim(parallel)
    assert first and second and first[0] != second[0] and jobs[0][2] not in {first[0], second[0]}
    assert worker.claim(parallel) is None
    with parallel() as db:
        teacher = db.get(ImportTeacher, jobs[1][0]); bind_principal(db, teacher)
        with pytest.raises(HTTPException) as error: queue.get_job(db, jobs[2][1], jobs[2][2])
        assert error.value.status_code == 404


def test_admission_limit_concurrent_duplicate_and_cross_teacher_http_isolation(parallel, monkeypatch):
    jobs = seeded_jobs(parallel, 2)
    teacher_id, assignment_id, job_id = jobs[0]
    def duplicate(_):
        with parallel() as db:
            teacher = db.get(ImportTeacher, teacher_id); bind_principal(db, teacher)
            result = queue.create(db, assignment_id); db.commit()
            return result['id']
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert set(pool.map(duplicate, range(8))) == {str(job_id)}
    monkeypatch.setattr(get_settings(), 'assignment_export_teacher_pending_limit', 1)
    with parallel() as db:
        db.get(Assignment, assignment_id).title = 'version two'; db.commit()
        # Existing queued version is superseded and does not consume capacity.
        bind_principal(db, db.get(ImportTeacher, teacher_id))
        replacement = queue.create(db, assignment_id); db.commit()
        assert replacement['id'] != str(job_id)
        job = db.get(Job, UUID(replacement['id']))
        job.status, job.lease_token, job.lease_until = 'preparing', uuid4(), now() + timedelta(seconds=90)
        db.get(Assignment, assignment_id).title = 'version three'; db.commit()
        with pytest.raises(HTTPException) as limit: queue.create(db, assignment_id)
        assert limit.value.status_code == 409
        db.rollback()
    monkeypatch.setattr(get_settings(), 'teaching_auth_enabled', True)
    monkeypatch.setattr(get_settings(), 'question_import_auth_enabled', True)
    monkeypatch.setattr('app.core.database.SessionLocal', parallel)
    def database():
        with parallel() as db:
            yield db
            db.commit()
    app.dependency_overrides[get_db] = database
    try:
        with parallel() as db:
            token = auth.start_session(db, db.get(ImportTeacher, jobs[1][0])); db.commit()
        client = TestClient(app)
        client.cookies.set(auth.COOKIE_NAME, token)
        base = f'/api/v1/assignments/{assignment_id}/export-jobs'
        assert client.get(base).status_code == 404
        assert client.get(base + f'/{job_id}').status_code == 404
        assert client.post(base + f'/{job_id}/cancel').status_code == 404
        assert client.get(base + f'/{job_id}/download').status_code == 404
        client.cookies.clear()
        assert client.post(base).status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_lifespan_gives_exports_a_separate_executor(monkeypatch):
    from app import main
    monkeypatch.setattr(get_settings(), 'assignment_export_embedded_worker', True)
    export_executors, teaching_executors = [], []
    async def idle(stop, *_args, **_kwargs): await stop.wait()
    async def export_loop(stop, executor):
        export_executors.append(executor)
        await stop.wait()
    async def teaching_loop(stop, executor):
        teaching_executors.append(executor)
        await stop.wait()
    for name in ('_maintenance_loop', '_question_import_loop'): monkeypatch.setattr(main, name, idle)
    for name in ('_assessment_loop', '_vision_page_loop', '_answer_upload_loop', '_assignment_grading_loop'):
        monkeypatch.setattr(main, name, teaching_loop)
    monkeypatch.setattr(main, '_export_loop', export_loop)
    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0)
            assert len(export_executors) == 1 and teaching_executors
            assert export_executors[0] is not teaching_executors[0]
    asyncio.run(run())
