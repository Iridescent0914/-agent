"""Separate oversized relabel inputs from stale question snapshots."""

from alembic import op
import sqlalchemy as sa


revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("question_relabel_jobs", sa.Column(
        "over_limit_count", sa.Integer(), nullable=False, server_default="0"))
    # Older jobs only stored the combined skipped counter. Restore the oversized
    # portion from the persisted per-question reason before serving the new UI.
    op.execute(sa.text("""
        UPDATE question_relabel_jobs AS job
        SET over_limit_count = LEAST(job.skipped_count, (
            SELECT count(*) FROM question_relabel_results AS result
            WHERE result.job_id = job.id
              AND result.uncertainty = '题目内容或图片超出模型上限，请人工选择考点'
        ))
    """))


def downgrade():
    op.drop_column("question_relabel_jobs", "over_limit_count")
