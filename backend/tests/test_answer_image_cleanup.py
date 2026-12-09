"""Weekly expiry uses isolated Postgres and fabricated provider results only."""
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.database import SessionLocal, engine
from app.models import (
    AnswerPageImage, AnswerUploadImage, Attempt, AttemptRevision, MaintenanceJob,
    StudentMastery, StudentLiteracyScore, StudentKnowledgeStatus, Submission,
    VisionPageCall, AssessmentCall, AnswerIdentityCall,
)
from app.services import answer_image_cleanup as cleanup, answer_image_policy as policy
from app.services import answer_pages, answer_uploads, vision_page_worker
from app.services.assessment import AssessmentProblem, now
from app.services.vision_budget import budget_state
from tests.test_assignment_grading import (
    base_context, context, real_context, photos, start, tick, complete_vision, finish,
)
from tests.test_assignment_answer_uploads import create
from tests.test_stage6_s3_pages import mutation, picture


@pytest.fixture(autouse=True)
def isolated_schedule(monkeypatch):
    assert engine.url.database.endswith("_test")
    monkeypatch.setattr(cleanup, "JOB_NAME", "photo-test-" + uuid4().hex)
    for key, value in {"answer_card_retention_days": 7,
                       "answer_card_cleanup_interval_days": 7,
                       "answer_card_cleanup_enabled": True}.items():
        monkeypatch.setattr(get_settings(), key, value)


def selected_image(db, original):
    return db.get(AnswerPageImage, UUID(original["pages"][0]["effective_image_id"]))


def test_old_30_day_photos_expire_at_7_days_before_weekly_job(real_context):
    db, factory, paper, batch_id = create(real_context, start=False)
    artifact, original = photos(real_context)
    page = selected_image(db, original)
    upload = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id))
    current = now()
    for image in (page, upload):
        image.stored_at = current - timedelta(days=8)
        image.retention_until = current + timedelta(days=22)
    db.commit()
    for read in (lambda: answer_pages.read_image(db, paper.id, artifact.id, page.id),
                 lambda: answer_uploads.read_image(db, paper.assignment_id, batch_id, upload.id)):
        with pytest.raises(AssessmentProblem) as error:
            read()
        assert error.value.status_code == 410
    view = answer_pages.collection_view(db, paper.id, artifact.id)
    assert not view["images"][0]["available"] and view["images"][0]["image_url"] is None
    assert view["images"][0]["retention_until"] <= current
    assert page.image_data and upload.image_data  # No deletion just for reading.
    result = cleanup.run_due_cleanup(as_of=current, session_factory=factory)
    assert result["status"] == "completed"
    assert result["answer_page_images"] >= 1 and result["answer_upload_images"] >= 1
    db.expire_all()
    assert page.image_data is None and upload.image_data is None


def test_expired_graded_photos_leave_answers_grades_profiles_and_fees(real_context):
    db, factory, paper, _, _ = real_context
    artifact, original = photos(real_context)
    start(real_context); tick(real_context); complete_vision(real_context); finish(real_context)
    db.commit()
    protected = (Submission, Attempt, AttemptRevision, StudentMastery,
                 StudentLiteracyScore, StudentKnowledgeStatus,
                 VisionPageCall, AssessmentCall, AnswerIdentityCall)
    def snapshot():
        return {model.__tablename__: [tuple(row) for row in db.execute(
            select(model.__table__).order_by(*model.__table__.primary_key.columns))] for model in protected}
    before, budget = snapshot(), budget_state(db)
    current = now() + timedelta(days=8)
    first = cleanup.run_due_cleanup(as_of=current, session_factory=factory)
    assert first["status"] == "completed" and first["answer_page_images"] >= 1
    db.expire_all()
    assert selected_image(db, original).image_data is None
    assert snapshot() == before and budget_state(db) == budget
    # A fresh session after a restart sees the same checkpoint, so it cannot
    # run an extra cleanup just because another process has started.
    with factory() as another:
        saved = cleanup.status(another)
        assert saved["last_completed_at"] == current
        assert saved["next_run_at"] == current + timedelta(days=7)
    assert cleanup.run_due_cleanup(as_of=current + timedelta(days=6),
                                   session_factory=factory)["status"] == "not_due"
    again = cleanup.run_due_cleanup(as_of=current + timedelta(days=7), session_factory=factory)
    assert again["status"] == "completed" and again["answer_page_images"] == 0


def test_new_upload_and_restored_old_row_receive_a_fresh_7_day_deadline(real_context):
    db, factory, paper, _, _ = real_context
    artifact, original = photos(real_context)
    image = selected_image(db, original)
    assert image.retention_until - image.stored_at == timedelta(days=7)
    image.created_at = image.stored_at - timedelta(days=40)
    image.retention_until = now() - timedelta(seconds=1)
    db.commit()
    cleanup.run_due_cleanup(session_factory=factory)
    db.expire_all()
    assert image.purged_at
    restored = answer_pages.upload_image(db, paper.id, artifact.id, 1,
        mutation(original["revision_no"]).model_copy(update={"replace_existing": True}), picture())
    assert restored["pages"][0]["effective_image_id"] == str(image.id)
    assert image.stored_at > image.created_at + timedelta(days=39)
    assert policy.available(image, now())
    assert image.retention_until - image.stored_at == timedelta(days=7)


def test_active_request_is_retried_without_waiting_another_week(real_context):
    db, factory, paper, _, _ = real_context
    artifact, original = photos(real_context)
    start(real_context); tick(real_context)
    claim = vision_page_worker.claim_one(factory)
    assert claim
    db.expire_all()
    image = selected_image(db, original)
    image.retention_until = now() - timedelta(seconds=1)
    db.commit()
    current = now()
    result = cleanup.run_due_cleanup(as_of=current, session_factory=factory)
    assert result["status"] == "pending"
    assert result["next_run_at"] <= current + timedelta(hours=1)
    db.expire_all()
    assert image.image_data
    vision_page_worker.finish(claim, None, None, "MODEL_TIMEOUT", factory,
        usage={"usage_status": "known", "synthetic": False, "cost_cny": .01})
    later = cleanup.run_due_cleanup(as_of=result["next_run_at"], session_factory=factory)
    assert later["status"] == "completed"
    db.expire_all()
    assert image.image_data is None
    assert db.get(VisionPageCall, claim.call_id).usage["cost_cny"] == .01


def test_failed_cleanup_rolls_back_bytes_and_checkpoint_then_retries(real_context, monkeypatch):
    db, factory, _, _, _ = real_context
    _, original = photos(real_context)
    image = selected_image(db, original)
    image.retention_until = now() - timedelta(seconds=1)
    db.commit()
    actual = cleanup.purge_expired_page_images
    def fail(*args, **kwargs):
        actual(*args, **kwargs)
        raise RuntimeError("offline failure after page cleanup")
    monkeypatch.setattr(cleanup, "purge_expired_page_images", fail)
    with pytest.raises(RuntimeError):
        cleanup.run_due_cleanup(session_factory=factory)
    db.expire_all()
    assert image.image_data and image.purged_at is None
    assert db.get(MaintenanceJob, cleanup.JOB_NAME) is None
    monkeypatch.setattr(cleanup, "purge_expired_page_images", actual)
    assert cleanup.run_due_cleanup(session_factory=factory)["status"] == "completed"


def test_shared_lock_prevents_two_processes_cleaning_at_once():
    with engine.begin() as locked:
        locked.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": cleanup.LOCK_KEY})
        assert cleanup.run_due_cleanup(session_factory=SessionLocal) == {"status": "busy"}


def test_disabled_job_and_retention_policy_change(real_context, monkeypatch):
    db, factory, _, _, _ = real_context
    _, original = photos(real_context)
    image = selected_image(db, original)
    image.stored_at = now() - timedelta(days=2)
    db.commit()
    monkeypatch.setattr(get_settings(), "answer_card_cleanup_enabled", False)
    assert cleanup.run_due_cleanup(session_factory=factory)["status"] == "disabled"
    assert db.get(MaintenanceJob, cleanup.JOB_NAME) is None
    monkeypatch.setattr(get_settings(), "answer_card_cleanup_enabled", True)
    assert cleanup.run_due_cleanup(session_factory=factory)["status"] == "completed"
    assert cleanup.run_due_cleanup(session_factory=factory)["status"] == "not_due"
    monkeypatch.setattr(get_settings(), "answer_card_retention_days", 1)
    assert cleanup.run_due_cleanup(session_factory=factory)["status"] == "completed"
    db.expire_all()
    assert image.image_data is None
