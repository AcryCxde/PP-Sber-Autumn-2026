"""Store accepted answer provenance and the source technical Run for a role skill."""

import sqlalchemy as sa
from alembic import op


revision = "20261207_0001"
down_revision = "20261204_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("project_runs", sa.Column("confirmed_answer", sa.JSON(none_as_null=True), nullable=True))
    op.add_column("project_runs", sa.Column("transport_run_id", sa.String(36), nullable=True))
    op.add_column("product_skills", sa.Column("technical_run_id", sa.String(36), nullable=True))


def downgrade() -> None:
    op.drop_column("product_skills", "technical_run_id")
    op.drop_column("project_runs", "transport_run_id")
    op.drop_column("project_runs", "confirmed_answer")
