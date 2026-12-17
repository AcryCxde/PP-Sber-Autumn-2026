"""Opt-in project workflow and immutable preparation inputs; legacy rows stay null."""

from alembic import op
import sqlalchemy as sa


revision = "20261217_0001"
down_revision = "20261208_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("workflow_version", sa.Integer(), nullable=True))
    op.add_column("projects", sa.Column("workflow_state", sa.JSON(), nullable=True))
    op.add_column("projects", sa.Column("team_state", sa.JSON(), nullable=True))
    op.add_column("product_runs", sa.Column("workflow_input", sa.JSON(), nullable=True))
    op.add_column("product_runs", sa.Column("workflow_phase", sa.String(20), nullable=True))
    op.create_table(
        "workflow_actions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(36), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_request_id", sa.String(64), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "client_request_id", name="uq_workflow_actions_key"),
    )


def downgrade() -> None:
    op.drop_table("workflow_actions")
    op.drop_column("product_runs", "workflow_phase")
    op.drop_column("product_runs", "workflow_input")
    op.drop_column("projects", "team_state")
    op.drop_column("projects", "workflow_state")
    op.drop_column("projects", "workflow_version")
