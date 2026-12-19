"""Lock one import batch at a time while scanning JSON-backed stage states."""

from collections.abc import Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import QuestionImportBatch
from app.services.account_tasks import active_owner


def iter_locked_batches(db: Session, *conditions: object) -> Iterator[QuestionImportBatch]:
    """Do not lock every review batch merely to find one runnable stage task."""
    conditions = (*conditions, active_owner(QuestionImportBatch.teacher_id))
    from app.services.question_import_control import automation_runnable
    conditions = (*conditions, automation_runnable())
    ids = list(db.scalars(select(QuestionImportBatch.id).where(*conditions)
                          .order_by(QuestionImportBatch.created_at, QuestionImportBatch.id)))
    for batch_id in ids:
        batch = db.scalar(select(QuestionImportBatch).where(
            QuestionImportBatch.id == batch_id, *conditions,
        ).limit(1).with_for_update(skip_locked=True))
        if batch is not None:
            yield batch
