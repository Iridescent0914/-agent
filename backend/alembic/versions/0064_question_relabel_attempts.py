"""Track dispatched model calls and costs across worker interruption."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("question_relabel_jobs", sa.Column(
        "unpriced_calls", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("question_relabel_jobs", sa.Column("failure_code", sa.String(40)))
    op.create_table(
        "question_relabel_attempts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), sa.ForeignKey(
            "question_relabel_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("worker_token", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("estimated_cny", sa.Float()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_question_relabel_attempts_job_status", "question_relabel_attempts",
                    ["job_id", "status"])


def downgrade():
    op.drop_index("ix_question_relabel_attempts_job_status", table_name="question_relabel_attempts")
    op.drop_table("question_relabel_attempts")
    op.drop_column("question_relabel_jobs", "failure_code")
    op.drop_column("question_relabel_jobs", "unpriced_calls")
