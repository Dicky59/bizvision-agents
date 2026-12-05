"""phase 2 A5: sending state of the report email and the reminder

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

_TIMES = ("report_email_claimed_at", "report_email_skipped_at", "reminder_claimed_at")


def upgrade() -> None:
    for name in _TIMES:
        op.add_column("assessments", sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column("assessments", sa.Column("unsubscribe_token_hash", sa.String(length=64)))
    op.create_unique_constraint(
        "uq_assessments_unsubscribe_token_hash", "assessments", ["unsubscribe_token_hash"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_assessments_unsubscribe_token_hash", "assessments", type_="unique")
    for name in ("unsubscribe_token_hash", *reversed(_TIMES)):
        op.drop_column("assessments", name)
