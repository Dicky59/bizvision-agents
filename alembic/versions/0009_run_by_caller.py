"""phase 2: mark assessments run from the CLI or the evals

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # the operator's own runs do not use up the visitors' daily cap
    op.add_column(
        "assessments",
        sa.Column("run_by_caller", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column("assessments", "run_by_caller")
