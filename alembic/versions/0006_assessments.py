"""phase 2: assessments, the crawl cache, and links from leads and usage_events

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _uuid() -> postgresql.UUID:
    return postgresql.UUID(as_uuid=True)


def _ts(name: str, *, nullable: bool = True, now: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.func.now() if now else None,
    )


def _id_and_timestamps() -> list[sa.Column]:
    return [
        sa.Column("id", _uuid(), primary_key=True),
        _ts("created_at", nullable=False, now=True),
        _ts("updated_at", nullable=False, now=True),
    ]


def upgrade() -> None:
    op.create_table(
        "assessment_crawls",
        *_id_and_timestamps(),
        sa.Column("cache_key", sa.Text(), nullable=False),
        sa.Column("normalised_domain", sa.String(length=255), nullable=False),
        sa.Column("pages", postgresql.JSONB(), nullable=False),
        sa.Column("max_pages", sa.Integer(), nullable=False),
        _ts("crawled_at", nullable=False),
        sa.UniqueConstraint("cache_key", name="uq_assessment_crawls_cache_key"),
    )
    op.create_index("ix_assessment_crawls_crawled_at", "assessment_crawls", ["crawled_at"])

    op.create_table(
        "assessments",
        *_id_and_timestamps(),
        sa.Column(
            "tenant_id",
            _uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("language", sa.String(length=8), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("normalised_domain", sa.String(length=255), nullable=False),
        sa.Column("industry", sa.String(length=64), nullable=False),
        sa.Column("company_size", sa.String(length=16), nullable=False),
        sa.Column("pain_point", sa.Text()),
        sa.Column(
            "crawl_cache_id",
            _uuid(),
            sa.ForeignKey("assessment_crawls.id", ondelete="SET NULL"),
        ),
        sa.Column("result", postgresql.JSONB()),
        sa.Column("preview", postgresql.JSONB()),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("email_token_hash", sa.String(length=64)),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        _ts("heartbeat_at"),
        _ts("completed_at"),
        sa.Column("error_code", sa.String(length=32)),
        sa.Column("cost_eur", sa.Numeric(18, 10), nullable=False, server_default="0"),
        _ts("unlocked_at"),
        _ts("report_emailed_at"),
        _ts("email_link_opened_at"),
        _ts("reminder_consent_at"),
        _ts("reminder_sent_at"),
        _ts("unsubscribed_at"),
        _ts("expires_at", nullable=False),
        sa.CheckConstraint(
            "status IN ('pending','crawling','analysing','writing','ready',"
            "'insufficient','failed')",
            name="ck_assessments_status",
        ),
        sa.UniqueConstraint("token_hash", name="uq_assessments_token_hash"),
        sa.UniqueConstraint("email_token_hash", name="uq_assessments_email_token_hash"),
    )
    op.create_index("ix_assessments_tenant_created", "assessments", ["tenant_id", "created_at"])
    op.create_index("ix_assessments_expires_at", "assessments", ["expires_at"])
    op.create_index("ix_assessments_crawl_cache_id", "assessments", ["crawl_cache_id"])

    # existing leads all came from the chat widget
    op.add_column(
        "leads", sa.Column("source", sa.String(length=16), nullable=False, server_default="chat")
    )
    op.create_check_constraint("ck_leads_source", "leads", "source IN ('chat','assessment')")
    for table in ("leads", "usage_events"):
        op.add_column(table, sa.Column("assessment_id", _uuid()))
        op.create_foreign_key(
            f"fk_{table}_assessment_id",
            table,
            "assessments",
            ["assessment_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(f"ix_{table}_assessment_id", table, ["assessment_id"])


def downgrade() -> None:
    for table in ("leads", "usage_events"):
        op.drop_index(f"ix_{table}_assessment_id", table_name=table)
        op.drop_constraint(f"fk_{table}_assessment_id", table, type_="foreignkey")
        op.drop_column(table, "assessment_id")
    op.drop_constraint("ck_leads_source", "leads", type_="check")
    op.drop_column("leads", "source")
    op.drop_table("assessments")
    op.drop_table("assessment_crawls")
