"""Add explicit idle expiry and public session identifiers.

Existing cookies have no trustworthy interaction timestamp. Revoke only those
sessions instead of extending them or changing any account or teaching data.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("DELETE FROM import_teacher_sessions"))
    op.add_column("import_teacher_sessions", sa.Column(
        "session_id", postgresql.UUID(as_uuid=True), nullable=False))
    op.add_column("import_teacher_sessions", sa.Column(
        "last_activity_at", sa.DateTime(timezone=True), nullable=False))
    op.create_unique_constraint("uq_import_teacher_sessions_session_id", "import_teacher_sessions", ["session_id"])


def downgrade() -> None:
    op.drop_constraint("uq_import_teacher_sessions_session_id", "import_teacher_sessions", type_="unique")
    op.drop_column("import_teacher_sessions", "last_activity_at")
    op.drop_column("import_teacher_sessions", "session_id")
