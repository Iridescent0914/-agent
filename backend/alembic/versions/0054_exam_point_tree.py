"""Add teacher-managed exam points below every catalog knowledge point."""

from __future__ import annotations

import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.services.exam_point_catalog import catalog_points


revision = "0054"
down_revision = "0053"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "exam_points",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("knowledge_point_key", sa.String(160), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("knowledge_point_key", "name", name="uq_exam_points_knowledge_name"),
    )
    op.create_index("ix_exam_points_knowledge_point_key", "exam_points", ["knowledge_point_key"])
    op.create_index("uq_exam_points_one_default", "exam_points", ["knowledge_point_key"], unique=True,
                    postgresql_where=sa.text("is_default"))
    points = catalog_points()
    if len({key for key, _, _ in points}) != len(points):
        raise ValueError("Catalog knowledge-point paths are not unique")
    table = sa.table("exam_points", sa.column("id", postgresql.UUID(as_uuid=True)),
                     sa.column("knowledge_point_key", sa.String), sa.column("name", sa.String),
                     sa.column("is_default", sa.Boolean), sa.column("sort_order", sa.Integer))
    op.bulk_insert(table, [
        {"id": uuid.uuid4(), "knowledge_point_key": key, "name": point["name"],
         "is_default": True, "sort_order": 0}
        for key, _, point in points
    ])
    op.add_column("questions", sa.Column("exam_point_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key("fk_questions_exam_point_id", "questions", "exam_points", ["exam_point_id"], ["id"],
                          ondelete="RESTRICT")
    op.create_index("ix_questions_exam_point_id", "questions", ["exam_point_id"])


def downgrade():
    op.drop_index("ix_questions_exam_point_id", table_name="questions")
    op.drop_constraint("fk_questions_exam_point_id", "questions", type_="foreignkey")
    op.drop_column("questions", "exam_point_id")
    op.drop_index("uq_exam_points_one_default", table_name="exam_points")
    op.drop_index("ix_exam_points_knowledge_point_key", table_name="exam_points")
    op.drop_table("exam_points")
