"""Assignment-scoped intake before a photo's paper and page are known."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AnswerUploadBatch(Base):
    __tablename__ = "answer_upload_batches"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    assignment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("assignments.id", ondelete="RESTRICT"), index=True)
    operation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True)
    expected_count: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), default="uploading")
    provider_config: Mapped[dict] = mapped_column(JSONB)
    external_images_reviewed: Mapped[bool] = mapped_column(Boolean, default=False)
    authorized_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("expected_count BETWEEN 1 AND 1000", name="ck_answer_upload_batch_count"),
        CheckConstraint("status IN ('uploading','queued','running','completed','needs_attention','cancelled')", name="ck_answer_upload_batch_status"),
    )


class AnswerUploadImage(Base):
    __tablename__ = "answer_upload_images"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("answer_upload_batches.id", ondelete="RESTRICT"), index=True)
    file_index: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(255))
    image_sha256: Mapped[str] = mapped_column(String(64))
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    byte_size: Mapped[int] = mapped_column(Integer)
    image_data: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    retention_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    stored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(24), default="uploaded")
    revision_no: Mapped[int] = mapped_column(Integer, default=1)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request_payload: Mapped[dict] = mapped_column(JSONB)
    observed_identity: Mapped[dict | None] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(80))
    duplicate_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("answer_upload_images.id", ondelete="RESTRICT"))
    paper_instance_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("paper_instances.id", ondelete="RESTRICT"))
    artifact_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("answer_card_artifacts.id", ondelete="RESTRICT"))
    page_no: Mapped[int | None] = mapped_column(Integer)
    answer_page_image_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("answer_page_images.id", ondelete="RESTRICT"))
    action_history: Mapped[list] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint("batch_id", "file_index", name="uq_answer_upload_file_index"),
        CheckConstraint("file_index >= 0 AND width > 0 AND height > 0 AND byte_size > 0 AND revision_no > 0 AND attempt_count >= 0", name="ck_answer_upload_image_counts"),
        CheckConstraint("page_no IS NULL OR page_no BETWEEN 1 AND 100", name="ck_answer_upload_page_no"),
        CheckConstraint("status IN ('uploaded','queued','running','identified','matched','needs_attention','failed','duplicate','ignored','cancelled')", name="ck_answer_upload_image_status"),
        Index("ix_answer_upload_identity_queue", "status", "created_at"),
        Index("ix_answer_upload_images_retry", "status", "next_attempt_at"),
    )


class AnswerIdentityCall(Base):
    __tablename__ = "answer_identity_calls"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    image_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("answer_upload_images.id", ondelete="RESTRICT"))
    call_no: Mapped[int] = mapped_column(Integer)
    lease_token: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True)
    provider: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24))
    raw_response: Mapped[str | None] = mapped_column(Text, deferred=True)
    parsed_response: Mapped[dict | None] = mapped_column(JSONB, deferred=True)
    usage: Mapped[dict] = mapped_column(JSONB)
    error_code: Mapped[str | None] = mapped_column(String(80))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("image_id", "call_no", name="uq_answer_identity_call_no"),)
