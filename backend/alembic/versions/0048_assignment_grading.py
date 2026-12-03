"""Durable assignment-wide automatic grading.

Revision ID: 0048
Revises: 0047
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("assignment_grading_runs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("assignment_id", pg.UUID(as_uuid=True), sa.ForeignKey("assignments.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("operation_id", pg.UUID(as_uuid=True), unique=True, nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("provider_config", pg.JSONB(), nullable=False),
        sa.Column("action_history", pg.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("revision_no > 0", name="ck_assignment_grading_revision"),
        sa.CheckConstraint("status IN ('queued','running','completed','needs_attention','cancelled')", name="ck_assignment_grading_status"))
    op.create_index("ix_assignment_grading_runs_assignment_id", "assignment_grading_runs", ["assignment_id"])
    op.create_index("uq_assignment_grading_active", "assignment_grading_runs", ["assignment_id"], unique=True,
                    postgresql_where=sa.text("status IN ('queued','running')"))
    op.create_table("assignment_grading_jobs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("run_id", pg.UUID(as_uuid=True), sa.ForeignKey("assignment_grading_runs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("paper_instance_id", pg.UUID(as_uuid=True), sa.ForeignKey("paper_instances.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("artifact_id", pg.UUID(as_uuid=True), sa.ForeignKey("answer_card_artifacts.id", ondelete="RESTRICT")),
        sa.Column("submission_id", pg.UUID(as_uuid=True), sa.ForeignKey("submissions.id", ondelete="RESTRICT")),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("snapshot", pg.JSONB(), nullable=False), sa.Column("summary", pg.JSONB(), nullable=False),
        sa.Column("error_code", sa.String(80)), sa.Column("error_message", sa.String(500)),
        sa.Column("action_history", pg.JSONB(), nullable=False),
        sa.Column("next_poll_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("run_id", "paper_instance_id", name="uq_assignment_grading_job_paper"),
        sa.CheckConstraint("status IN ('queued','extracting','equivalence','completed','needs_attention','failed','skipped','cancelled')",
                           name="ck_assignment_grading_job_status"))
    op.create_index("ix_assignment_grading_jobs_run_id", "assignment_grading_jobs", ["run_id"])
    op.create_index("ix_assignment_grading_job_queue", "assignment_grading_jobs", ["status", "next_poll_at"])
    op.create_index("uq_assignment_grading_active_paper", "assignment_grading_jobs", ["paper_instance_id"], unique=True,
                    postgresql_where=sa.text("status IN ('queued','extracting','equivalence')"))


def downgrade():
    op.drop_table("assignment_grading_jobs")
    op.drop_table("assignment_grading_runs")
