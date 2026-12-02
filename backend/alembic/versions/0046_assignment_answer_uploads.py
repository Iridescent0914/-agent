"""Assignment-level photo uploads and blind paper/page identification.

Revision ID: 0046
Revises: 0045
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("answer_upload_batches",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("assignment_id", pg.UUID(as_uuid=True), sa.ForeignKey("assignments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("operation_id", pg.UUID(as_uuid=True), unique=True, nullable=False),
        sa.Column("expected_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("provider_config", pg.JSONB(), nullable=False),
        sa.Column("external_images_reviewed", sa.Boolean(), nullable=False),
        sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("expected_count BETWEEN 1 AND 1000", name="ck_answer_upload_batch_count"),
        sa.CheckConstraint("status IN ('uploading','queued','running','completed','needs_attention','cancelled')", name="ck_answer_upload_batch_status"))
    op.create_index("ix_answer_upload_batches_assignment_id", "answer_upload_batches", ["assignment_id"])
    op.create_table("answer_upload_images",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("batch_id", pg.UUID(as_uuid=True), sa.ForeignKey("answer_upload_batches.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("file_index", sa.Integer(), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("image_sha256", sa.String(64), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False), sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False), sa.Column("image_data", sa.LargeBinary()),
        sa.Column("retention_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("purged_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False), sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("lease_token", pg.UUID(as_uuid=True)), sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("request_payload", pg.JSONB(), nullable=False), sa.Column("observed_identity", pg.JSONB()),
        sa.Column("error_code", sa.String(80)),
        sa.Column("duplicate_of", pg.UUID(as_uuid=True), sa.ForeignKey("answer_upload_images.id", ondelete="RESTRICT")),
        sa.Column("paper_instance_id", pg.UUID(as_uuid=True), sa.ForeignKey("paper_instances.id", ondelete="RESTRICT")),
        sa.Column("artifact_id", pg.UUID(as_uuid=True), sa.ForeignKey("answer_card_artifacts.id", ondelete="RESTRICT")),
        sa.Column("page_no", sa.Integer()),
        sa.Column("answer_page_image_id", pg.UUID(as_uuid=True), sa.ForeignKey("answer_page_images.id", ondelete="RESTRICT")),
        sa.Column("action_history", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("batch_id", "file_index", name="uq_answer_upload_file_index"),
        sa.CheckConstraint("file_index >= 0 AND width > 0 AND height > 0 AND byte_size > 0 AND revision_no > 0 AND attempt_count >= 0", name="ck_answer_upload_image_counts"),
        sa.CheckConstraint("page_no IS NULL OR page_no BETWEEN 1 AND 100", name="ck_answer_upload_page_no"),
        sa.CheckConstraint("status IN ('uploaded','queued','running','identified','matched','needs_attention','failed','duplicate','ignored','cancelled')", name="ck_answer_upload_image_status"))
    op.create_index("ix_answer_upload_images_batch_id", "answer_upload_images", ["batch_id"])
    op.create_index("ix_answer_upload_identity_queue", "answer_upload_images", ["status", "created_at"])
    op.create_table("answer_identity_calls",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("image_id", pg.UUID(as_uuid=True), sa.ForeignKey("answer_upload_images.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("call_no", sa.Integer(), nullable=False),
        sa.Column("lease_token", pg.UUID(as_uuid=True), unique=True, nullable=False),
        sa.Column("provider", sa.String(64), nullable=False), sa.Column("status", sa.String(24), nullable=False),
        sa.Column("raw_response", sa.Text()), sa.Column("parsed_response", pg.JSONB()),
        sa.Column("usage", pg.JSONB(), nullable=False), sa.Column("error_code", sa.String(80)),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False), sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("image_id", "call_no", name="uq_answer_identity_call_no"))


def downgrade():
    op.drop_table("answer_identity_calls")
    op.drop_table("answer_upload_images")
    op.drop_table("answer_upload_batches")
