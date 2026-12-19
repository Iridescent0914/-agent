"""Count unreadable images separately from other manual-review reasons."""

from alembic import op
import sqlalchemy as sa


revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("question_relabel_jobs", sa.Column(
        "unreadable_image_count", sa.Integer(), nullable=False, server_default="0"))
    op.execute(sa.text("""
        UPDATE question_relabel_jobs AS job
        SET unreadable_image_count = LEAST(
            GREATEST(job.uncertain_count - job.over_limit_count, 0),
            (SELECT count(*) FROM question_relabel_results AS result
             WHERE result.job_id = job.id
               AND result.uncertainty = '题图不可读取，请人工核对')
        )
    """))


def downgrade():
    op.drop_column("question_relabel_jobs", "unreadable_image_count")
