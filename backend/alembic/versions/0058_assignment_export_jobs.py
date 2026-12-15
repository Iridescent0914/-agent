"""Durable class export jobs, progress, leases and expiring results."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("assignment_export_jobs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("assignment_id", pg.UUID(as_uuid=True), sa.ForeignKey("assignments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("teacher_id", pg.UUID(as_uuid=True), sa.ForeignKey("import_teachers.id", ondelete="RESTRICT")),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("input_signature", pg.JSONB(), nullable=False),
        sa.Column("total_count", sa.Integer(), nullable=False),
        sa.Column("completed_count", sa.Integer(), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("lease_token", pg.UUID(as_uuid=True)), sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("filename", sa.String(240), nullable=False), sa.Column("storage_key", sa.String(120)),
        sa.Column("error_code", sa.String(50)), sa.Column("error_message", sa.String(500)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)), sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)))
    for column in ("assignment_id", "teacher_id"):
        op.create_index("ix_assignment_export_jobs_" + column, "assignment_export_jobs", [column])
    op.create_index("ix_assignment_export_queue", "assignment_export_jobs", ["status", "created_at"])
    op.create_index("uq_assignment_export_active", "assignment_export_jobs", ["teacher_id", "assignment_id", "fingerprint"], unique=True,
        postgresql_where=sa.text("status IN ('queued','preparing','rendering','packaging')"))


def downgrade():
    op.drop_table("assignment_export_jobs")
