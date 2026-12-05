import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TABLES = {
    "tenants",
    "sources",
    "chunks",
    "ingest_jobs",
    "conversations",
    "messages",
    "leads",
    "usage_events",
    "assessments",
    "assessment_crawls",
}


def run_alembic(url: str, *args: str) -> None:
    env = {**os.environ, "ALEMBIC_DATABASE_URL": url}
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
    )


async def test_upgrade_and_downgrade(test_engine: AsyncEngine, test_database_url: str) -> None:
    run_alembic(test_database_url, "downgrade", "base")
    run_alembic(test_database_url, "upgrade", "head")

    async with test_engine.connect() as conn:
        tables = {
            r[0]
            for r in await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        }
        assert EXPECTED_TABLES <= tables

        ext = await conn.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'"))
        assert ext.scalar() == 1

        indexes = {
            r[0]
            for r in await conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'chunks'")
            )
        }
        assert {"ix_chunks_embedding_hnsw", "ix_chunks_tsv"} <= indexes

        source_indexes = {
            r[0]
            for r in await conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'sources'")
            )
        }
        assert "uq_sources_identity" in source_indexes

        lead_cols = {
            r[0]
            for r in await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = 'leads'"
                )
            )
        }
        assert "language" in lead_cols
        lead_indexes = {
            r[0]
            for r in await conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'leads'")
            )
        }
        assert "ix_leads_tenant_email" in lead_indexes
        assert {"source", "assessment_id"} <= lead_cols

    run_alembic(test_database_url, "downgrade", "base")
    async with test_engine.connect() as conn:
        tables = {
            r[0]
            for r in await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        }
        assert not (EXPECTED_TABLES & tables)

    run_alembic(test_database_url, "upgrade", "head")


async def test_0006_marks_existing_leads_as_chat_and_downgrades(
    test_engine: AsyncEngine, test_database_url: str
) -> None:
    run_alembic(test_database_url, "upgrade", "head")
    run_alembic(test_database_url, "downgrade", "0005")
    try:
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO tenants (id, slug, name, config, public_key, status) VALUES "
                    "(gen_random_uuid(), 't-mig0006', 'M', '{}', 'pk_mig0006', 'active')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO leads (id, tenant_id, name, email, consent_at, "
                    "privacy_notice_version) SELECT gen_random_uuid(), id, 'n', 'a@example.com', "
                    "now(), 'v1' FROM tenants WHERE slug = 't-mig0006'"
                )
            )
        run_alembic(test_database_url, "upgrade", "head")
        async with test_engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT l.source, l.assessment_id FROM leads l JOIN tenants t "
                        "ON t.id = l.tenant_id WHERE t.slug = 't-mig0006'"
                    )
                )
            ).one()
        assert (row.source, row.assessment_id) == ("chat", None)
    finally:
        run_alembic(test_database_url, "upgrade", "head")
        async with test_engine.begin() as conn:
            await conn.execute(text("DELETE FROM tenants WHERE slug = 't-mig0006'"))


async def test_0007_empties_the_crawl_cache(
    test_engine: AsyncEngine, test_database_url: str
) -> None:
    """Old entries know nothing of forms: reading them would say the site has none."""
    run_alembic(test_database_url, "upgrade", "head")
    run_alembic(test_database_url, "downgrade", "0006")
    try:
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO assessment_crawls (id, cache_key, normalised_domain, pages, "
                    "max_pages, crawled_at) VALUES (gen_random_uuid(), 'mig0007.test/', "
                    "'mig0007.test', '[]', 10, now())"
                )
            )
        run_alembic(test_database_url, "upgrade", "head")
        async with test_engine.connect() as conn:
            left = await conn.execute(text("SELECT count(*) FROM assessment_crawls"))
            assert left.scalar() == 0
    finally:
        run_alembic(test_database_url, "upgrade", "head")


async def test_0008_adds_visitor_has_and_downgrades(
    test_engine: AsyncEngine, test_database_url: str
) -> None:
    query = text(
        "SELECT data_type, is_nullable FROM information_schema.columns "
        "WHERE table_name = 'assessments' AND column_name = 'visitor_has'"
    )
    run_alembic(test_database_url, "upgrade", "head")
    try:
        async with test_engine.connect() as conn:
            assert (await conn.execute(query)).one() == ("ARRAY", "YES")
        run_alembic(test_database_url, "downgrade", "0007")
        async with test_engine.connect() as conn:
            assert (await conn.execute(query)).first() is None
    finally:
        run_alembic(test_database_url, "upgrade", "head")


async def test_0009_adds_run_by_caller_and_downgrades(
    test_engine: AsyncEngine, test_database_url: str
) -> None:
    query = text(
        "SELECT data_type, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_name = 'assessments' AND column_name = 'run_by_caller'"
    )
    run_alembic(test_database_url, "upgrade", "head")
    try:
        async with test_engine.connect() as conn:
            assert (await conn.execute(query)).one() == ("boolean", "NO", "false")
        run_alembic(test_database_url, "downgrade", "0008")
        async with test_engine.connect() as conn:
            assert (await conn.execute(query)).first() is None
    finally:
        run_alembic(test_database_url, "upgrade", "head")


async def test_0010_adds_the_email_state_and_downgrades(
    test_engine: AsyncEngine, test_database_url: str
) -> None:
    query = text(
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'assessments' "
        "AND column_name IN ('report_email_claimed_at', 'report_email_skipped_at', "
        "'reminder_claimed_at', 'unsubscribe_token_hash')"
    )
    run_alembic(test_database_url, "upgrade", "head")
    try:
        async with test_engine.connect() as conn:
            assert (await conn.execute(query)).scalar_one() == 4
        run_alembic(test_database_url, "downgrade", "0009")
        async with test_engine.connect() as conn:
            assert (await conn.execute(query)).scalar_one() == 0
    finally:
        run_alembic(test_database_url, "upgrade", "head")
