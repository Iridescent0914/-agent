"""Persist the answer photo cleanup schedule and last upload time."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("answer_page_images", "answer_upload_images"):
        op.add_column(table, sa.Column("stored_at", sa.DateTime(timezone=True), nullable=True))
    # A restored page keeps its original row ID/created_at. Its latest upload
    # event, rather than its initial creation, starts the retention clock.
    op.execute("""
        UPDATE answer_page_images AS image SET stored_at = COALESCE(
            (SELECT max(event.created_at) FROM answer_page_events AS event
             WHERE event.after_image_id = image.id AND event.action IN ('upload', 'restore')),
            image.created_at)
    """)
    op.execute("UPDATE answer_upload_images SET stored_at = created_at")
    for table in ("answer_page_images", "answer_upload_images"):
        op.alter_column(table, "stored_at", nullable=False, server_default=sa.func.now())
    op.create_table("maintenance_jobs",
        sa.Column("name", sa.String(80), primary_key=True),
        sa.Column("policy", postgresql.JSONB(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_completed_at", sa.DateTime(timezone=True)),
        sa.Column("last_result", postgresql.JSONB(), nullable=False))


def downgrade():
    op.drop_table("maintenance_jobs")
    for table in ("answer_upload_images", "answer_page_images"):
        op.drop_column(table, "stored_at")
