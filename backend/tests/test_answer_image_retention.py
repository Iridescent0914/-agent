"""Storage lifecycle regressions use an isolated DB and offline provider results."""
from copy import deepcopy
from uuid import UUID

import pytest
from sqlalchemy import func, select

from app.models import AnswerPageImage, AnswerUploadImage, AssignmentGradingJob, Submission, VisionPageCall, VisionPageTask
from app.services import answer_image_retention as retention, answer_pages, answer_uploads, answer_upload_worker, vision_page_worker
from app.services.assessment import AssessmentProblem
from app.services.vision_budget import budget_state
from tests.test_assignment_grading import base_context, context, real_context, photos, start, tick, complete_vision, finish
from tests.test_assignment_answer_uploads import create, identity, transport
from tests.test_stage6_s3_pages import mutation, picture
from tests.test_stage6_s1 import protected_counts


def test_replacement_reclaims_old_bytes_and_replay_cannot_restore_them(real_context):
    db, _, paper, _, _ = real_context
    artifact, original = photos(real_context)
    old_id = UUID(original['pages'][0]['effective_image_id'])
    latest = answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(original['revision_no']), picture('red'))
    assert db.get(AnswerPageImage, old_id).image_data is None
    with pytest.raises(AssessmentProblem) as expired:
        answer_pages.read_image(db, paper.id, artifact.id, old_id)
    assert expired.value.status_code == 410
    replay = answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(latest['revision_no']), picture())
    assert replay['pages'] == latest['pages'] and replay['reused']
    restored = answer_pages.upload_image(db, paper.id, artifact.id, 1,
        mutation(latest['revision_no']).model_copy(update={'replace_existing':True}), picture())
    assert restored['pages'][0]['effective_image_id'] == str(old_id)
    assert answer_pages.read_image(db, paper.id, artifact.id, old_id)


def test_submitted_paper_rejects_every_photo_write_and_keeps_profile(real_context):
    db, _, paper, _, _ = real_context
    artifact, original = photos(real_context)
    start(real_context); tick(real_context); complete_vision(real_context)
    finish(real_context)
    before = protected_counts(db)
    view = answer_pages.collection_view(db, paper.id, artifact.id)
    assert view['submission_id'] and not view['is_writable']
    for operation in (
        lambda: answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(view['revision_no']), picture('red')),
        lambda: answer_pages.select_image(db, paper.id, artifact.id, 1, mutation(view['revision_no'])),
    ):
        with pytest.raises(AssessmentProblem) as locked:
            operation()
        assert locked.value.code == 'ALREADY_SUBMITTED'
    assert answer_pages.collection_view(db, paper.id, artifact.id)['pages'] == original['pages']
    assert protected_counts(db) == before
    assert retention.reclaim_unused_answer_images(db)['retired_page_images'] == 0
    assert answer_pages.read_image(db, paper.id, artifact.id, UUID(view['pages'][0]['effective_image_id']))


def test_replacement_defers_cleanup_until_inflight_extraction_finishes(real_context):
    db, factory, paper, _, _ = real_context
    artifact, original = photos(real_context)
    start(real_context); tick(real_context)
    claim = vision_page_worker.claim_one(factory)
    assert claim
    db.expire_all()
    old_id = db.get(VisionPageTask, claim.task_id).image_id
    replacement = answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(original['revision_no']), picture('red'))
    assert db.get(AnswerPageImage, old_id).image_data is not None
    db.commit()
    vision_page_worker.finish(claim, None, None, 'MODEL_TIMEOUT', factory,
        usage={'usage_status':'known', 'synthetic':False, 'cost_cny':0.01})
    db.expire_all()
    assert db.get(AnswerPageImage, old_id).image_data is None
    assert db.get(VisionPageTask, claim.task_id).status == 'stale'
    assert db.get(VisionPageCall, claim.call_id).usage['cost_cny'] == .01
    assert answer_pages.collection_view(db, paper.id, artifact.id)['pages'] == replacement['pages']


def test_cancel_removes_unused_upload_record(real_context):
    db, _, paper, batch_id = create(real_context, start=False)
    image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id))
    image_id = image.id
    result = answer_uploads.cancel_batch(db, paper.assignment_id, batch_id)
    assert result['status'] == 'cancelled' and result['images'] == []
    assert db.get(AnswerUploadImage, image_id) is None


def test_cancel_keeps_inflight_row_and_billing_then_clears_bytes(real_context):
    db, factory, paper, batch_id = create(real_context)
    claim = answer_upload_worker.claim_one(factory)
    db.expire_all()
    answer_uploads.cancel_batch(db, paper.assignment_id, batch_id)
    assert db.get(AnswerUploadImage, claim.image_id).image_data is not None
    db.commit()
    answer_upload_worker.finish(claim, 'offline completion', {}, None, factory,
        usage={'usage_status':'known', 'synthetic':False, 'cost_cny':0.01})
    db.expire_all()
    image = db.get(AnswerUploadImage, claim.image_id)
    assert image and image.purged_at and image.image_data is None
    before = budget_state(db)
    retention.reclaim_unused_answer_images(db)
    assert budget_state(db) == before and before['estimated_cost_cny'] == .01


def test_matched_upload_keeps_one_photo_and_preview_works(real_context):
    db, factory, paper, _, _ = real_context
    artifact, _ = photos(real_context)
    db, factory, paper, batch_id = create(real_context)
    assert answer_upload_worker.process_one(factory, transport(identity(paper, artifact)))
    answer_upload_worker.finalize_ready(factory)
    db.expire_all()
    image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id))
    assert image.status == 'matched' and image.answer_page_image_id
    assert image.image_data is None and image.purged_at is None
    data = answer_uploads.read_image(db, paper.assignment_id, batch_id, image.id)
    assert data == db.get(AnswerPageImage, image.answer_page_image_id).image_data
    before = budget_state(db)
    retention.reclaim_unused_answer_images(db)
    assert budget_state(db) == before


def test_explicit_retake_resolves_old_batches_photo_conflicts(real_context):
    from app.schemas.answer_uploads import AnswerUploadAction
    db, factory, paper, _, _ = real_context
    artifact, _ = photos(real_context)
    _, _, _, first_batch = create(real_context, [picture('red')])
    answer_upload_worker.process_one(factory, transport(identity(paper, artifact)))
    answer_upload_worker.finalize_ready(factory)
    _, _, _, second_batch = create(real_context, [picture('blue')])
    answer_upload_worker.process_one(factory, transport(identity(paper, artifact)))
    answer_upload_worker.finalize_ready(factory)
    db.expire_all()
    selected = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == second_batch))
    answer_uploads.image_action(db, paper.assignment_id, second_batch, selected.id, 'use',
        AnswerUploadAction(expected_revision_no=selected.revision_no))
    assert selected.status == 'matched' and selected.purged_at is None
    previous = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == first_batch))
    assert previous.status == 'ignored' and previous.image_data is None
    from app.services.assignment_grading import _photo_conflict
    assert not _photo_conflict(db, paper.id)


def test_cleanup_protects_submitted_evidence_even_after_legacy_photo_switch(real_context):
    db, _, paper, _, _ = real_context
    artifact, original = photos(real_context)
    start(real_context); tick(real_context); complete_vision(real_context); finish(real_context)
    from app.models import AnswerPageCollection
    collection = db.scalar(select(AnswerPageCollection).where(AnswerPageCollection.artifact_id == artifact.id))
    old_id = UUID(original['pages'][0]['effective_image_id'])
    old = db.get(AnswerPageImage, old_id)
    # Reproduce a legacy inconsistent pointer without editing immutable evidence.
    other = AnswerPageImage(collection_id=collection.id, image_sha256='f'*64, width=1, height=1,
        byte_size=1, image_data=b'x', retention_until=old.retention_until)
    db.add(other); db.flush()
    collection.effective_pages = {'1':str(other.id)}
    db.flush()
    before = protected_counts(db)
    assert retention.retire_collection_images(db, collection) == 0
    assert old.image_data and other.image_data and protected_counts(db) == before


def test_historical_cleanup_requires_scope_and_cannot_touch_other_teachers(real_context, monkeypatch):
    from app.core.config import get_settings
    from app.models import Assignment, ImportTeacher, AnswerPageCollection
    db, _, paper, _, _ = real_context
    first = ImportTeacher(username='cleanup-first', password_hash='offline-unused', is_admin=False, is_active=True)
    second = ImportTeacher(username='cleanup-second', password_hash='offline-unused', is_admin=False, is_active=True)
    db.add_all([first, second]); db.flush()
    db.get(Assignment, paper.assignment_id).teacher_id = second.id
    artifact, _ = photos(real_context)
    collection = db.scalar(select(AnswerPageCollection).where(AnswerPageCollection.artifact_id == artifact.id))
    before = next(iter(db.scalars(select(AnswerPageImage).where(AnswerPageImage.collection_id == collection.id))))
    extra = AnswerPageImage(collection_id=collection.id, image_sha256='e'*64, width=1, height=1,
        byte_size=1, image_data=b'z', retention_until=before.retention_until)
    db.add(extra); db.flush()
    monkeypatch.setattr(get_settings(), 'app_env', 'development')
    with pytest.raises(ValueError, match='explicit teacher scope'):
        retention.reclaim_unused_answer_images(db)
    assert retention.reclaim_unused_answer_images(db, teacher_ids=[first.id])['retired_page_images'] == 0
    assert extra.image_data == b'z'
    assert retention.reclaim_unused_answer_images(db, teacher_ids=[second.id])['retired_page_images'] == 1
    assert extra.image_data is None and before.image_data
