"""Exact catalog duplicate checks shared by single-question edits and pool admission."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import Question
from app.services.question_fingerprint_v2 import catalog_content_key, fingerprint


def lock_question_catalog(db: Session) -> None:
    # Match the S6 batch-commit lock so its final duplicate check cannot race
    # with a single-question create, edit, or pool confirmation.
    db.execute(text('LOCK TABLE questions IN SHARE ROW EXCLUSIVE MODE'))


def find_exact_duplicate(
    db: Session, key: dict | None, *, exclude_id: UUID | None = None,
    ready_only: bool = False,
) -> Question | None:
    digest = fingerprint(key)
    if digest is None:
        return None
    query = select(Question).where(
        Question.exact_fingerprint_v2 == digest,
        Question.archived_at.is_(None),
    )
    if exclude_id is not None:
        query = query.where(Question.id != exclude_id)
    if ready_only:
        query = query.where(Question.grading_readiness == 'machine_ready')
    for question in db.scalars(query.order_by(Question.original_qid, Question.id)):
        current_key = catalog_content_key(
            question.question_text, question.options, question.assets,
            has_image=question.has_image,
        )
        if current_key == key:
            return question
    return None
