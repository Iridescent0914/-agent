"""Durable whole-catalog question relabel runs."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class QuestionRelabelJob(Base):
    __tablename__ = "question_relabel_jobs"
    __table_args__ = (
        Index("uq_question_relabel_active", "status", unique=True,
              postgresql_where=text("status IN ('queued', 'processing')")),
        Index("ix_question_relabel_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    requested_by: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued")
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    catalog: Mapped[dict] = mapped_column(JSONB, nullable=False)
    questions: Mapped[list[dict]] = mapped_column(JSONB, nullable=False)
    cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_count: Mapped[int] = mapped_column(Integer, nullable=False)
    processed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unchanged_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    uncertain_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    over_limit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unreadable_image_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    confirmed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unpriced_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    budget_cny: Mapped[float] = mapped_column(Float, nullable=False)
    estimated_cny: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    worker_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    failure_code: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionRelabelAttempt(Base):
    __tablename__ = "question_relabel_attempts"
    __table_args__ = (Index("ix_question_relabel_attempts_job_status", "job_id", "status"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("question_relabel_jobs.id", ondelete="CASCADE"), nullable=False)
    worker_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="in_flight")
    estimated_cny: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionRelabelResult(Base):
    __tablename__ = "question_relabel_results"
    __table_args__ = (
        Index("ix_question_relabel_results_filter", "job_id", "status", "suggested_exam_point_id"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("question_relabel_jobs.id", ondelete="CASCADE"), primary_key=True)
    question_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    snapshot_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    suggested_exam_point_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    suggested_question_type: Mapped[str | None] = mapped_column(String(32))
    suggested_difficulty: Mapped[int | None] = mapped_column(Integer)
    uncertainty: Mapped[str | None] = mapped_column(Text)
    confirmed_exam_point_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    confirmed_question_type: Mapped[str | None] = mapped_column(String(32))
    confirmed_difficulty: Mapped[int | None] = mapped_column(Integer)
    confirmed_by: Mapped[str | None] = mapped_column(String(80))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QuestionRelabelReviewDraft(Base):
    """One teacher's unfinished choice for one relabel result."""

    __tablename__ = "question_relabel_review_drafts"
    __table_args__ = (Index("ix_relabel_review_drafts_filter", "job_id", "reviewer_key", "decision"),)

    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("question_relabel_jobs.id", ondelete="CASCADE"), primary_key=True)
    reviewer_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    question_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    review_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    selection: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    decision: Mapped[str | None] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                  onupdate=func.now(), nullable=False)
