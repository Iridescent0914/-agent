"""Account revocation versions, one-use recovery grants and business audit."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("import_teachers", sa.Column("auth_version", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("import_teachers", sa.Column("password_reset_required", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("import_teacher_sessions", sa.Column("auth_version", sa.Integer(), nullable=False, server_default="1"))
    op.create_table("password_reset_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("teacher_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("import_teachers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("auth_version", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)), sa.Column("revoked_at", sa.DateTime(timezone=True)))
    op.create_index("ix_password_reset_grants_teacher_id", "password_reset_grants", ["teacher_id"])
    op.create_table("business_audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("actor_id", postgresql.UUID(as_uuid=True)), sa.Column("actor_username", sa.String(80)),
        sa.Column("action", sa.String(160), nullable=False), sa.Column("object_type", sa.String(40), nullable=False),
        sa.Column("object_id", postgresql.UUID(as_uuid=True)), sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(200), nullable=False, server_default=""),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    for column in ("actor_id", "object_id", "occurred_at"):
        op.create_index("ix_business_audit_events_" + column, "business_audit_events", [column])


def downgrade():
    op.drop_table("business_audit_events")
    op.drop_table("password_reset_grants")
    op.drop_column("import_teacher_sessions", "auth_version")
    op.drop_column("import_teachers", "password_reset_required")
    op.drop_column("import_teachers", "auth_version")
