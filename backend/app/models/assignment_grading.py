"""Durable assignment-wide grading, with one independently committed student job."""
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AssignmentGradingRun(Base):
    __tablename__ = "assignment_grading_runs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    assignment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assignments.id", ondelete="RESTRICT"), index=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True)
    status: Mapped[str] = mapped_column(String(24), default="queued")
    revision_no: Mapped[int] = mapped_column(Integer, default=1)
    provider_config: Mapped[dict] = mapped_column(JSONB)
    action_history: Mapped[list] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("revision_no > 0", name="ck_assignment_grading_revision"),
        CheckConstraint("status IN ('queued','running','completed','needs_attention','cancelled')", name="ck_assignment_grading_status"),
        Index("uq_assignment_grading_active", "assignment_id", unique=True,
              postgresql_where=text("status IN ('queued','running')")),
    )


class AssignmentGradingJob(Base):
    __tablename__ = "assignment_grading_jobs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assignment_grading_runs.id", ondelete="RESTRICT"), index=True)
    paper_instance_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("paper_instances.id", ondelete="RESTRICT"))
    artifact_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("answer_card_artifacts.id", ondelete="RESTRICT"))
    submission_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("submissions.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(String(24), default="queued")
    snapshot: Mapped[dict] = mapped_column(JSONB, default=dict)
    summary: Mapped[dict] = mapped_column(JSONB, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(String(500))
    action_history: Mapped[list] = mapped_column(JSONB, default=list)
    next_poll_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("run_id", "paper_instance_id", name="uq_assignment_grading_job_paper"),
        CheckConstraint("status IN ('queued','extracting','equivalence','completed','needs_attention','failed','skipped','cancelled')",
                        name="ck_assignment_grading_job_status"),
        Index("ix_assignment_grading_job_queue", "status", "next_poll_at"),
        Index("uq_assignment_grading_active_paper", "paper_instance_id", unique=True,
              postgresql_where=text("status IN ('queued','extracting','equivalence')")),
    )
