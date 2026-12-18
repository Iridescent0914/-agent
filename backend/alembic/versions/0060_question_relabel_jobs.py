"""Durable whole-catalog question relabel runs."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "question_relabel_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("requested_by", sa.String(80), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("catalog", postgresql.JSONB(), nullable=False),
        sa.Column("questions", postgresql.JSONB(), nullable=False),
        sa.Column("cursor", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_count", sa.Integer(), nullable=False),
        sa.Column("processed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unchanged_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("uncertain_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("budget_cny", sa.Float(), nullable=False),
        sa.Column("estimated_cny", sa.Float(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text()),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
    )
    op.create_index("uq_question_relabel_active", "question_relabel_jobs", ["status"], unique=True,
                    postgresql_where=sa.text("status IN ('queued', 'processing')"))
    op.create_index("ix_question_relabel_created", "question_relabel_jobs", ["created_at"])


def downgrade():
    op.drop_index("ix_question_relabel_created", table_name="question_relabel_jobs")
    op.drop_index("uq_question_relabel_active", table_name="question_relabel_jobs")
    op.drop_table("question_relabel_jobs")
