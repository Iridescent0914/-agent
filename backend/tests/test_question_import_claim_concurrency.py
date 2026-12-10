"""Database claims used by the parallel import worker pools."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import delete

from app.core.database import SessionLocal, engine
from app.models import ImportTeacher, QuestionImportBatch
from app.services.question_import import OWNER_SCOPE
from app.services.question_import_worker import claim_one
from app.services.question_import_claim import iter_locked_batches
from app.services.question_import_s2_worker import claim_s2


def claim_s3_batch(db):
    row = next(iter_locked_batches(
        db, QuestionImportBatch.owner_scope == OWNER_SCOPE,
        QuestionImportBatch.status == "review_pending",
        QuestionImportBatch.stage == "s2_completed",
    ), None)
    return (row.id, None) if row is not None else None


@pytest.mark.parametrize("status,stage,claim", [
    ("uploaded", "files_saved", claim_one),
    ("uploaded", "s2_queued", claim_s2),
    ("review_pending", "s2_completed", claim_s3_batch),
])
def test_parallel_workers_claim_distinct_batches(status, stage, claim):
    assert engine.url.database.endswith("_test"), "concurrent claim test requires an isolated database"
    ids = [uuid4(), uuid4()]
    with SessionLocal() as db:
        for batch_id in ids:
            db.add(QuestionImportBatch(
                id=batch_id, owner_scope=OWNER_SCOPE,
                request_fingerprint=str(uuid4()), catalog_snapshot_sha256="0" * 64,
                source_mode="questions_only", status=status, stage=stage,
                files=[], checkpoint={}, expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            ))
        db.commit()

    first_claimed = Event()
    release_first = Event()

    def first():
        with SessionLocal() as db:
            claimed = claim(db)
            first_claimed.set()
            release_first.wait(timeout=5)
            db.commit()
            return claimed

    def second():
        with SessionLocal() as db:
            claimed = claim(db)
            db.commit()
            return claimed

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first_job = pool.submit(first)
            assert first_claimed.wait(timeout=3)
            second_job = pool.submit(second)
            try:
                second_claim = second_job.result(timeout=3)
            finally:
                release_first.set()
            first_claim = first_job.result(timeout=3)
        assert first_claim is not None and second_claim is not None
        assert {first_claim[0], second_claim[0]} == set(ids)
    finally:
        release_first.set()
        with SessionLocal() as db:
            db.execute(delete(QuestionImportBatch).where(QuestionImportBatch.id.in_(ids)))
            db.commit()


@pytest.mark.parametrize("status,stage,claim", [
    ("uploaded", "files_saved", claim_one),
    ("uploaded", "s2_queued", claim_s2),
    ("review_pending", "s2_completed", claim_s3_batch),
])
@pytest.mark.parametrize("reset", [False, True])
def test_disabled_or_recovering_owner_is_not_claimed_until_restored(status, stage, claim, reset):
    assert engine.url.database.endswith("_test")
    with SessionLocal() as db:
        teacher = ImportTeacher(username="paused_" + uuid4().hex[:16], password_hash="unused",
            is_active=reset, is_admin=False, password_reset_required=reset)
        db.add(teacher); db.flush()
        batch = QuestionImportBatch(owner_scope=OWNER_SCOPE, teacher_id=teacher.id,
            request_fingerprint=str(uuid4()), catalog_snapshot_sha256="0" * 64,
            source_mode="questions_only", status=status, stage=stage,
            files=[], checkpoint={}, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        db.add(batch); db.flush()
        assert claim(db) is None
        teacher.is_active, teacher.password_reset_required = True, False
        db.flush()
        claimed = claim(db)
        assert claimed is not None and claimed[0] == batch.id
        db.rollback()
