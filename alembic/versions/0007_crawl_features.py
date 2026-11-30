"""phase 2: the forms, chat and booking widgets found while crawling

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A cache entry from before this column would read as "this site has no forms". It is only
    # a cache (7 days): empty it. Assessments that point to it keep their rows (SET NULL).
    op.execute("DELETE FROM assessment_crawls")
    op.add_column(
        "assessment_crawls",
        sa.Column(
            "features", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
    )


def downgrade() -> None:
    op.drop_column("assessment_crawls", "features")
