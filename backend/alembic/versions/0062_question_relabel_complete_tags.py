"""Store complete AI and teacher-reviewed question labels."""

from alembic import op
import sqlalchemy as sa


revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("question_relabel_results", sa.Column("suggested_question_type", sa.String(32)))
    op.add_column("question_relabel_results", sa.Column("suggested_difficulty", sa.Integer()))
    op.add_column("question_relabel_results", sa.Column("confirmed_question_type", sa.String(32)))
    op.add_column("question_relabel_results", sa.Column("confirmed_difficulty", sa.Integer()))


def downgrade():
    op.drop_column("question_relabel_results", "confirmed_difficulty")
    op.drop_column("question_relabel_results", "confirmed_question_type")
    op.drop_column("question_relabel_results", "suggested_difficulty")
    op.drop_column("question_relabel_results", "suggested_question_type")
