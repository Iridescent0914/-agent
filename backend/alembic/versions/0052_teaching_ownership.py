"""Scope teaching data to the existing teacher accounts.

Historical rows keep NULL ownership and remain visible only to administrators.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("school_classes", "students", "assignments"):
        op.add_column(table, sa.Column("teacher_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("import_teachers.id", ondelete="RESTRICT"), nullable=True))
        op.create_index(f"ix_{table}_teacher_id", table, ["teacher_id"])
    for table, column in (("school_classes", "name"), ("students", "student_code")):
        op.drop_constraint(f"{table}_{column}_key", table, type_="unique")
        op.create_unique_constraint(f"uq_{table}_teacher_{column}", table, ["teacher_id", column])
        op.create_index(f"uq_{table}_legacy_{column}", table, [column], unique=True,
            postgresql_where=sa.text("teacher_id IS NULL"))


def downgrade():
    # Refuse an unsafe downgrade if different teachers now use the same name/code.
    connection = op.get_bind()
    for table, column in (("school_classes", "name"), ("students", "student_code")):
        duplicate = connection.execute(sa.text(
            f"SELECT 1 FROM {table} GROUP BY {column} HAVING count(*) > 1 LIMIT 1")).first()
        if duplicate:
            raise RuntimeError("Teaching ownership cannot be removed while duplicate teacher-local identifiers exist")
    for table, column in (("school_classes", "name"), ("students", "student_code")):
        op.drop_index(f"uq_{table}_legacy_{column}", table_name=table)
        op.drop_constraint(f"uq_{table}_teacher_{column}", table, type_="unique")
        op.create_unique_constraint(f"{table}_{column}_key", table, [column])
    for table in ("assignments", "students", "school_classes"):
        op.drop_index(f"ix_{table}_teacher_id", table_name=table)
        op.drop_column(table, "teacher_id")
