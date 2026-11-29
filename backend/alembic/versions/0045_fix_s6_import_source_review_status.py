"""Align S6 imported teacher approvals with the formal question pool contract.

Revision ID: 0045
Revises: 0044
"""

from alembic import op
import sqlalchemy as sa

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("""
        UPDATE questions
        SET source_review_status = 'reviewed'
        WHERE source_review_status = 'teacher_approved'
          AND import_batch_id IS NOT NULL
          AND import_item_id IS NOT NULL
    """))


def downgrade() -> None:
    # Historical approved imports remain reviewed; reversing them would remove
    # valid questions from the automatic pool.
    pass
