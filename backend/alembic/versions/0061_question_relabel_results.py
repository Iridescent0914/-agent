"""Reviewable per-question relabel suggestions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("question_relabel_jobs", sa.Column(
        "confirmed_count", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "question_relabel_results",
        sa.Column("job_id", postgresql.UUID(as_uuid=True), sa.ForeignKey(
            "question_relabel_jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("question_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("snapshot_revision", sa.Integer(), nullable=False),
        sa.Column("snapshot_fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("suggested_exam_point_id", postgresql.UUID(as_uuid=True)),
        sa.Column("uncertainty", sa.Text()),
        sa.Column("confirmed_exam_point_id", postgresql.UUID(as_uuid=True)),
        sa.Column("confirmed_by", sa.String(80)),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_question_relabel_results_filter", "question_relabel_results",
                    ["job_id", "status", "suggested_exam_point_id"])


def downgrade():
    op.drop_index("ix_question_relabel_results_filter", table_name="question_relabel_results")
    op.drop_table("question_relabel_results")
    op.drop_column("question_relabel_jobs", "confirmed_count")
