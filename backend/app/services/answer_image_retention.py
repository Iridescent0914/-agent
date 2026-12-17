"""Reclaim photo bytes while preserving paid-call and submitted evidence links.

Callers lock the collection or batch first. Upload rows are always skipped when
locked elsewhere, avoiding a collection -> batch lock inversion with routing.
"""
from datetime import timedelta

from sqlalchemy import String, and_, cast, exists, func, or_, select

from app.core.config import get_settings
from app.models import (
    AnswerIdentityCall, AnswerPageCollection, AnswerPageImage, AnswerTranscription,
    AnswerCardArtifact, AnswerUploadBatch, AnswerUploadImage, Assignment, PaperInstance, VisionPageCall, VisionPageTask,
)
from app.services.assessment import now
from app.services import answer_image_policy as image_policy


def _in_flight(db, *, image_id=None, upload_id=None, current):
    # Cancelled HTTP can still finish. A crashed worker must not retain bytes
    # forever after the provider timeout/lease recovery window has elapsed.
    cutoff = current - timedelta(seconds=max(120, get_settings().stage6_vision_lease_seconds))
    if image_id and db.scalar(select(VisionPageCall.id).join(VisionPageTask,
            VisionPageTask.id == VisionPageCall.task_id).where(VisionPageTask.image_id == image_id,
            VisionPageCall.status == "running", VisionPageCall.started_at > cutoff).limit(1)):
        return True
    query = select(AnswerIdentityCall.id).where(AnswerIdentityCall.status == "running",
                                               AnswerIdentityCall.started_at > cutoff)
    if upload_id:
        query = query.where(AnswerIdentityCall.image_id == upload_id)
    else:
        query = query.join(AnswerUploadImage, AnswerUploadImage.id == AnswerIdentityCall.image_id).where(
            AnswerUploadImage.answer_page_image_id == image_id)
    return db.scalar(query.limit(1)) is not None


def _purge(image, current):
    image.image_data, image.purged_at = None, current
    image.retention_until = min(image.retention_until, current)


def _defer(image, current):
    image.retention_until = min(image.retention_until,
        current + timedelta(seconds=max(120, get_settings().stage6_vision_lease_seconds)))


def resolve_page_conflicts(db, collection, page_no, *, source_upload_id=None):
    """An explicit new selection also supersedes older batches' rejected photos."""
    query = select(AnswerUploadImage).where(AnswerUploadImage.artifact_id == collection.artifact_id,
        AnswerUploadImage.page_no == page_no, AnswerUploadImage.status == "needs_attention",
        AnswerUploadImage.error_code.in_(["DUPLICATE_PAGE", "EXISTING_PAGE_CONFLICT"]))
    if source_upload_id:
        query = query.where(AnswerUploadImage.id != source_upload_id)
    for image in db.scalars(query.with_for_update(skip_locked=True)):
        current = now()
        image.status, image.error_code = "ignored", None
        image.revision_no += 1
        image.action_history = [*image.action_history, {"action": "another_photo_selected", "at": current.isoformat()}]
        if not _in_flight(db, upload_id=image.id, current=current):
            _purge(image, current)
    db.flush()


def retire_collection_images(db, collection, *, current=None):
    """The current page and every submitted source remain protected."""
    current = current or now()
    protected = set(collection.effective_pages.values())
    for head in db.scalars(select(AnswerTranscription).where(
            AnswerTranscription.collection_id == collection.id, AnswerTranscription.submission_id.is_not(None))):
        from app.services.answer_transcription import submitted_state
        head = submitted_state(db, head)
        protected.update(str(page["image_id"]) for page in [*head.evidence.get("pages", []),
            *head.evidence.get("previous_pages", [])] if page.get("image_id"))
    count = 0
    for image in db.scalars(select(AnswerPageImage).where(AnswerPageImage.collection_id == collection.id,
            AnswerPageImage.purged_at.is_(None))):
        if str(image.id) in protected:
            continue
        if _in_flight(db, image_id=image.id, current=current):
            _defer(image, current)
            continue
        _purge(image, current)
        count += 1
        # Keep identifiers used by immutable events and model call ledgers.
        uploads = db.scalars(select(AnswerUploadImage).where(AnswerUploadImage.answer_page_image_id == image.id)
                             .with_for_update(skip_locked=True)).all()
        for upload in uploads:
            if _in_flight(db, upload_id=upload.id, current=current):
                continue
            _purge(upload, current)
            if upload.status == "matched":
                upload.status, upload.error_code = "ignored", None
                upload.revision_no += 1
                upload.action_history = [*upload.action_history, {"action": "superseded", "at": current.isoformat()}]
    db.flush()
    return count


def release_upload_images(db, *, batch_id=None, teacher_ids=None, current=None):
    """Discard abandoned captures and hand matched originals off to page storage."""
    current = current or now()
    unused = ~exists(select(AnswerIdentityCall.id).where(AnswerIdentityCall.image_id == AnswerUploadImage.id))
    query = select(AnswerUploadImage).where(or_(AnswerUploadImage.image_data.is_not(None),
        and_(AnswerUploadImage.status.in_(["cancelled", "ignored"]), unused))).order_by(AnswerUploadImage.id)
    if batch_id:
        query = query.where(AnswerUploadImage.batch_id == batch_id)
    if teacher_ids is not None:
        query = query.join(AnswerUploadBatch, AnswerUploadBatch.id == AnswerUploadImage.batch_id).join(
            Assignment, Assignment.id == AnswerUploadBatch.assignment_id).where(Assignment.teacher_id.in_(teacher_ids))
    rows = list(db.scalars(query.with_for_update(skip_locked=True)))
    removed = released = 0
    for image in rows:
        if _in_flight(db, upload_id=image.id, current=current):
            if image.status in {"cancelled", "ignored"}:
                _defer(image, current)
            continue
        page = db.get(AnswerPageImage, image.answer_page_image_id) if image.answer_page_image_id else None
        if image.status in {"matched", "duplicate"} and page and image_policy.available(page, current):
            if image.image_sha256 == page.image_sha256:
                if image.image_data is not None:
                    image.image_data = None
                    released += 1
                image.retention_until = min(image_policy.deadline(image), image_policy.deadline(page))
            continue
        if image.status not in {"cancelled", "ignored"} and not (
                image.status in {"matched", "duplicate"} and page and page.purged_at is not None):
            continue
        # Nothing has consumed these unbound uploads: their records can go too.
        has_call = db.scalar(select(AnswerIdentityCall.id).where(AnswerIdentityCall.image_id == image.id).limit(1))
        has_duplicate = db.scalar(select(AnswerUploadImage.id).where(AnswerUploadImage.duplicate_of == image.id).limit(1))
        if not page and not has_call and not has_duplicate:
            db.delete(image)
            removed += 1
        elif image.purged_at is None:
            _purge(image, current)
            released += 1
    db.flush()
    return {"removed_uploads": removed, "released_upload_copies": released}


def reclaim_unused_answer_images(db, *, teacher_ids=None):
    if not teacher_ids and get_settings().app_env != "test":
        raise ValueError("Historical cleanup requires an explicit teacher scope")
    values = func.jsonb_each_text(AnswerPageCollection.effective_pages).table_valued("key", "value")
    current_ids = select(values.c.value).correlate(AnswerPageCollection)
    retired = select(AnswerPageImage.collection_id).join(AnswerPageCollection,
        AnswerPageCollection.id == AnswerPageImage.collection_id).where(AnswerPageImage.purged_at.is_(None),
        cast(AnswerPageImage.id, String).not_in(current_ids))
    query = select(AnswerPageCollection).where(AnswerPageCollection.id.in_(retired))
    if teacher_ids is not None:
        query = query.join(AnswerCardArtifact, AnswerCardArtifact.id == AnswerPageCollection.artifact_id).join(
            PaperInstance, PaperInstance.id == AnswerCardArtifact.paper_instance_id).join(
            Assignment, Assignment.id == PaperInstance.assignment_id).where(Assignment.teacher_id.in_(teacher_ids))
    collections = list(db.scalars(query.order_by(AnswerPageCollection.id).with_for_update(
        skip_locked=True, of=AnswerPageCollection)))
    retired = sum(retire_collection_images(db, collection) for collection in collections)
    return {"retired_page_images": retired, **release_upload_images(db, teacher_ids=teacher_ids)}
