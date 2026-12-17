"""Persist delayed retries without occupying model or worker capacity."""
from alembic import op
import sqlalchemy as sa

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("answer_upload_images", "vision_page_tasks", "assessment_tasks"):
        op.add_column(table, sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
        op.create_index(f"ix_{table}_retry", table, ["status", "next_attempt_at"])


def downgrade():
    for table in ("assessment_tasks", "vision_page_tasks", "answer_upload_images"):
        op.drop_index(f"ix_{table}_retry", table_name=table)
        op.drop_column(table, "next_attempt_at")
