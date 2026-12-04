"""Add teacher accounts and ownership for private import batches.

Existing batches keep a NULL teacher_id and are visible only to an import admin.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "import_teachers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("username", sa.String(80), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(200), nullable=False),
        sa.Column("is_admin", sa.Boolean(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "import_teacher_sessions",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("teacher_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("import_teachers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_import_teacher_sessions_teacher_id", "import_teacher_sessions", ["teacher_id"])
    op.create_index("ix_import_teacher_sessions_expires_at", "import_teacher_sessions", ["expires_at"])
    op.add_column("question_import_batches", sa.Column(
        "teacher_id", postgresql.UUID(as_uuid=True),
        sa.ForeignKey("import_teachers.id", ondelete="RESTRICT"), nullable=True))
    op.create_index("ix_question_import_batches_teacher_id", "question_import_batches", ["teacher_id"])


def downgrade() -> None:
    op.drop_index("ix_question_import_batches_teacher_id", table_name="question_import_batches")
    op.drop_column("question_import_batches", "teacher_id")
    op.drop_index("ix_import_teacher_sessions_expires_at", table_name="import_teacher_sessions")
    op.drop_index("ix_import_teacher_sessions_teacher_id", table_name="import_teacher_sessions")
    op.drop_table("import_teacher_sessions")
    op.drop_table("import_teachers")
