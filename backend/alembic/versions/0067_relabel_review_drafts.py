"""Persist teacher-scoped relabel review drafts and deferred decisions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "question_relabel_review_drafts",
        sa.Column("job_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("question_relabel_jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("reviewer_key", sa.String(40), primary_key=True),
        sa.Column("question_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("review_revision", sa.Integer(), nullable=False),
        sa.Column("selection", postgresql.JSONB(), nullable=False),
        sa.Column("decision", sa.String(16)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_relabel_review_drafts_filter", "question_relabel_review_drafts",
                    ["job_id", "reviewer_key", "decision"])


def downgrade():
    op.drop_index("ix_relabel_review_drafts_filter", table_name="question_relabel_review_drafts")
    op.drop_table("question_relabel_review_drafts")
