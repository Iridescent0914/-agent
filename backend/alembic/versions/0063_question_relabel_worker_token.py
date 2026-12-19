"""Fence late results from expired whole-bank relabel attempts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("question_relabel_jobs", sa.Column(
        "worker_token", postgresql.UUID(as_uuid=True), nullable=True))


def downgrade():
    op.drop_column("question_relabel_jobs", "worker_token")
