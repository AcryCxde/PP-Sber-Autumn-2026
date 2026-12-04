"""Store the original bytes of a skill archive for an approved version."""

from alembic import op
import sqlalchemy as sa


revision = "20261204_0001"
down_revision = "20261124_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "product_skills",
        sa.Column(
            "approval_id", sa.String(36),
            sa.ForeignKey("artifact_approvals.id", ondelete="CASCADE"), primary_key=True,
        ),
        sa.Column("rules_sha256", sa.String(64), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("archive", sa.LargeBinary, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("product_skills")
