"""Assessment rows (tenant isolation), the crawl cache, retention and erasure."""

import asyncio
import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.assessments import crawl_cache
from core.assessments import repository as repo
from core.db.models import Assessment, AssessmentCrawl, Lead, UsageEvent
from core.leads import repository as lead_repo
from core.leads.service import cleanup_tenant
from tests.api_helpers import tenant_config

SM = async_sessionmaker[AsyncSession]
NOW = datetime.now(UTC)
PAGES = [{"url": "https://x.test/", "title": "X", "language": "fi", "text": "teksti"}]


@pytest.fixture
async def cache_prefix(sessionmaker: SM) -> AsyncIterator[str]:
    """The cache has no tenant, so tenant cleanup does not remove test rows."""
    prefix = f"{uuid.uuid4().hex}.test"
    yield prefix
    async with sessionmaker() as s, s.begin():
        await s.execute(delete(AssessmentCrawl).where(AssessmentCrawl.cache_key.startswith(prefix)))


def token_hash() -> str:
    return hashlib.sha256(uuid.uuid4().bytes).hexdigest()


async def make(
    s: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    expires_at: datetime | None = None,
    visitor_has: list[str] | None = None,
) -> Assessment:
    return await repo.create_assessment(
        s,
        tenant_id,
        assessment_id=uuid.uuid4(),
        language="fi",
        url="https://x.test/",
        normalised_domain="x.test",
        industry="accounting",
        company_size="1-4",
        pain_point=None,
        token_hash=token_hash(),
        expires_at=expires_at or NOW + timedelta(days=7),
        visitor_has=visitor_has or [],
    )


async def cache(s: AsyncSession, key: str, *, max_pages: int = 10, at: datetime = NOW) -> uuid.UUID:
    return await crawl_cache.upsert(
        s,
        key,
        normalised_domain="x.test",
        pages=PAGES,
        features=[],
        max_pages=max_pages,
        now=at,
    )


async def make_lead(s: AsyncSession, tenant_id: uuid.UUID, email: str) -> Lead:
    return await lead_repo.create_lead(
        s,
        tenant_id,
        conversation_id=None,
        name="Name",
        email=email,
        phone=None,
        message=None,
        language="fi",
        consent_at=NOW,
        privacy_notice_version="v1",
    )


async def cached_keys(s: AsyncSession, prefix: str) -> list[str]:
    stmt = select(AssessmentCrawl.cache_key).where(AssessmentCrawl.cache_key.startswith(prefix))
    return sorted((await s.execute(stmt)).scalars())


# ---------------------------------------------------------------- tenant isolation


async def test_create_defaults(sessionmaker: SM, tenant_id: uuid.UUID) -> None:
    async with sessionmaker() as s, s.begin():
        a = await make(s, tenant_id)
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, a.id)
    assert row is not None and row.tenant_id == tenant_id
    assert (row.status, row.attempts, row.cost_eur) == ("pending", 0, 0)
    assert row.result is None and row.unlocked_at is None


async def test_get_and_list_are_tenant_scoped(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        mine = await make(s, tenant_id)
        theirs = await make(s, other_tenant_id)
    async with sessionmaker() as s:
        assert await repo.get_assessment(s, tenant_id, theirs.id) is None
        assert [a.id for a in await repo.list_assessments(s, tenant_id)] == [mine.id]


async def test_token_lookup_matches_both_tokens_within_the_tenant_until_expiry(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    email_hash = token_hash()
    async with sessionmaker() as s, s.begin():
        a = await make(s, tenant_id)
        a.email_token_hash = email_hash
    async with sessionmaker() as s:
        for h in (a.token_hash, email_hash):
            found = await repo.get_by_token_hash(s, tenant_id, h, now=NOW)
            assert found is not None and found.id == a.id
            assert await repo.get_by_token_hash(s, other_tenant_id, h, now=NOW) is None
            later = NOW + timedelta(days=8)
            assert await repo.get_by_token_hash(s, tenant_id, h, now=later) is None
        assert await repo.get_by_token_hash(s, tenant_id, token_hash(), now=NOW) is None


async def test_token_hashes_are_unique(sessionmaker: SM, tenant_id: uuid.UUID) -> None:
    async with sessionmaker() as s, s.begin():
        a = await make(s, tenant_id)
    with pytest.raises(IntegrityError):
        async with sessionmaker() as s, s.begin():
            b = await make(s, tenant_id)
            b.token_hash = a.token_hash


async def test_set_status_is_scoped_and_stamps_times(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        a = await make(s, tenant_id)
    async with sessionmaker() as s, s.begin():
        assert not await repo.set_status(s, other_tenant_id, a.id, "ready", now=NOW)
        assert await repo.set_status(s, tenant_id, a.id, "crawling", now=NOW)
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, a.id)
    assert row is not None and row.status == "crawling"
    assert row.heartbeat_at == NOW and row.completed_at is None
    async with sessionmaker() as s, s.begin():
        await repo.set_status(s, tenant_id, a.id, "failed", now=NOW, error_code="unreachable")
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, a.id)
    assert row is not None and (row.completed_at, row.error_code) == (NOW, "unreachable")


async def test_unknown_status_is_rejected_by_the_database(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    with pytest.raises(IntegrityError):
        async with sessionmaker() as s, s.begin():
            a = await make(s, tenant_id)
            await repo.set_status(s, tenant_id, a.id, "done", now=NOW)  # type: ignore[arg-type]


async def test_link_crawl_is_scoped_and_requires_an_existing_crawl(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID, cache_prefix: str
) -> None:
    async with sessionmaker() as s, s.begin():
        a = await make(s, tenant_id)
        crawl_id = await cache(s, f"{cache_prefix}/")
    async with sessionmaker() as s, s.begin():
        assert not await repo.link_crawl(s, other_tenant_id, a.id, crawl_id)
        assert not await repo.link_crawl(s, tenant_id, a.id, uuid.uuid4())
        assert await repo.link_crawl(s, tenant_id, a.id, crawl_id)


async def test_link_lead_requires_both_rows_in_the_tenant(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        mine = await make(s, tenant_id)
        theirs = await make(s, other_tenant_id)
        lead = await make_lead(s, tenant_id, "a@example.com")
        assert lead.source == "chat" and lead.assessment_id is None
    async with sessionmaker() as s, s.begin():
        assert not await repo.link_lead(s, tenant_id, lead.id, theirs.id)
        assert not await repo.link_lead(s, other_tenant_id, lead.id, theirs.id)
        assert await repo.link_lead(s, tenant_id, lead.id, mine.id)
    async with sessionmaker() as s:
        row = await lead_repo.get_lead(s, tenant_id, lead.id)
    assert row is not None and (row.source, row.assessment_id) == ("assessment", mine.id)


# ---------------------------------------------------------------- crawl cache


async def test_cache_is_keyed_by_the_whole_start_url(sessionmaker: SM, cache_prefix: str) -> None:
    async with sessionmaker() as s, s.begin():
        a = await cache(s, f"{cache_prefix}/firm-a")
        b = await cache(s, f"{cache_prefix}/firm-b")
    assert a != b
    async with sessionmaker() as s:
        hit = await crawl_cache.get_fresh(s, f"{cache_prefix}/firm-a", max_pages=10, now=NOW)
        miss = await crawl_cache.get_fresh(s, f"{cache_prefix}/", max_pages=10, now=NOW)
    assert hit is not None and hit.id == a and hit.pages == PAGES
    assert miss is None


async def test_cache_expires_after_seven_days(sessionmaker: SM, cache_prefix: str) -> None:
    key = f"{cache_prefix}/"
    async with sessionmaker() as s, s.begin():
        await cache(s, key, at=NOW - timedelta(days=7, seconds=1))
        await cache(s, f"{key}fresh", at=NOW - timedelta(days=6))
    async with sessionmaker() as s:
        assert await crawl_cache.get_fresh(s, key, max_pages=10, now=NOW) is None
    async with sessionmaker() as s, s.begin():
        assert await crawl_cache.delete_expired(s, NOW) >= 1
    async with sessionmaker() as s:
        assert await cached_keys(s, cache_prefix) == [f"{key}fresh"]


async def test_smaller_crawl_is_not_reused_for_a_larger_request(
    sessionmaker: SM, cache_prefix: str
) -> None:
    key = f"{cache_prefix}/"
    async with sessionmaker() as s, s.begin():
        await cache(s, key, max_pages=3)
    async with sessionmaker() as s:
        assert await crawl_cache.get_fresh(s, key, max_pages=10, now=NOW) is None
        assert await crawl_cache.get_fresh(s, key, max_pages=3, now=NOW) is not None


async def test_concurrent_upserts_leave_one_row(sessionmaker: SM, cache_prefix: str) -> None:
    async def write() -> uuid.UUID:
        async with sessionmaker() as s, s.begin():
            return await cache(s, f"{cache_prefix}/")

    ids = await asyncio.gather(*(write() for _ in range(4)))
    assert len(set(ids)) == 1


# ---------------------------------------------------------------- retention and erasure


async def test_cleanup_deletes_only_the_tenants_expired_assessments(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    past = NOW - timedelta(seconds=1)
    async with sessionmaker() as s, s.begin():
        expired = await make(s, tenant_id, expires_at=past)
        live = await make(s, tenant_id)
        foreign = await make(s, other_tenant_id, expires_at=past)
        lead = await make_lead(s, tenant_id, "a@example.com")
        await repo.link_lead(s, tenant_id, lead.id, expired.id)
        usage = UsageEvent(
            tenant_id=tenant_id,
            assessment_id=expired.id,
            operation="assessment_profile",
            provider="anthropic",
            model="m",
            cost_eur=0.01,
        )
        s.add(usage)
    res = await cleanup_tenant(sessionmaker, tenant_id, tenant_config("x"), now=NOW)
    assert res.assessments == 1
    async with sessionmaker() as s:
        assert [a.id for a in await repo.list_assessments(s, tenant_id)] == [live.id]
        assert await repo.get_assessment(s, other_tenant_id, foreign.id) is not None
        # the lead and the cost record outlive the report
        kept_lead = await lead_repo.get_lead(s, tenant_id, lead.id)
        kept_usage = await s.get(UsageEvent, usage.id)
    assert kept_lead is not None and kept_lead.assessment_id is None
    assert kept_lead.source == "assessment"
    assert kept_usage is not None and kept_usage.assessment_id is None


async def test_erasure_removes_assessments_and_unshared_cached_pages(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID, cache_prefix: str
) -> None:
    own_key, shared_key = f"{cache_prefix}/own", f"{cache_prefix}/shared"
    async with sessionmaker() as s, s.begin():
        own_crawl = await cache(s, own_key)
        shared_crawl = await cache(s, shared_key)
        first = await make(s, tenant_id)
        second = await make(s, tenant_id)
        unrelated = await make(s, tenant_id)
        foreign = await make(s, other_tenant_id)
        await repo.link_crawl(s, tenant_id, first.id, own_crawl)
        await repo.link_crawl(s, tenant_id, second.id, shared_crawl)
        await repo.link_crawl(s, other_tenant_id, foreign.id, shared_crawl)
        for assessment, tid in (
            (first, tenant_id),
            (second, tenant_id),
            (foreign, other_tenant_id),
        ):
            lead = await make_lead(s, tid, "anna@example.com")
            await repo.link_lead(s, tid, lead.id, assessment.id)
    async with sessionmaker() as s, s.begin():
        erased = await lead_repo.delete_by_email(s, tenant_id, "Anna@example.com")
    assert (erased.leads, erased.conversations, erased.assessments) == (2, 0, 2)
    async with sessionmaker() as s:
        assert [a.id for a in await repo.list_assessments(s, tenant_id)] == [unrelated.id]
        assert await repo.get_assessment(s, other_tenant_id, foreign.id) is not None
        assert await cached_keys(s, cache_prefix) == [shared_key]


async def test_erase_ignores_other_tenants_ids(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        foreign = await make(s, other_tenant_id)
    async with sessionmaker() as s, s.begin():
        assert await repo.erase(s, tenant_id, [foreign.id]) == 0
    async with sessionmaker() as s:
        assert await repo.get_assessment(s, other_tenant_id, foreign.id) is not None


async def test_delete_expired_is_tenant_scoped(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        await make(s, other_tenant_id, expires_at=NOW - timedelta(days=1))
    async with sessionmaker() as s, s.begin():
        assert await repo.delete_expired(s, tenant_id, NOW) == 0
        assert await repo.delete_expired(s, other_tenant_id, NOW) == 1


# ---------------------------------------------------------------- results and cost


async def test_save_result_is_tenant_isolated(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        a = await make(s, tenant_id)
    async with sessionmaker() as s, s.begin():
        assert not await repo.save_result(s, other_tenant_id, a.id, result={"x": 1}, preview=None)
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, a.id)
        assert row is not None and row.result is None
    async with sessionmaker() as s, s.begin():
        assert await repo.save_result(s, tenant_id, a.id, result={"x": 1}, preview=None)
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, a.id)
        assert row is not None and row.result == {"x": 1} and row.preview is None


async def test_refresh_cost_sums_only_the_tenants_own_usage(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        a = await make(s, tenant_id)
    async with sessionmaker() as s, s.begin():
        # a row of another tenant pointing here must not count
        for tid, cost in ((tenant_id, 0.01), (tenant_id, 0.02), (other_tenant_id, 5.0)):
            s.add(
                UsageEvent(
                    tenant_id=tid,
                    assessment_id=a.id,
                    operation="assessment_profile",
                    provider="p",
                    model="m",
                    input_tokens=1,
                    output_tokens=1,
                    cost_eur=cost,
                )
            )
    async with sessionmaker() as s, s.begin():
        assert await repo.refresh_cost(s, tenant_id, a.id) == pytest.approx(0.03)
        await repo.refresh_cost(s, other_tenant_id, a.id)
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, a.id)
        assert row is not None and float(row.cost_eur) == pytest.approx(0.03)


async def test_visitor_has_is_stored_per_tenant_and_empty_is_null(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    async with sessionmaker() as s, s.begin():
        none = (await make(s, tenant_id)).id
        some = (await make(s, tenant_id, visitor_has=["chat", "booking"])).id
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, some)
        assert row is not None and row.visitor_has == ["chat", "booking"]
        empty = await repo.get_assessment(s, tenant_id, none)
        assert empty is not None and empty.visitor_has is None
        assert await repo.get_assessment(s, other_tenant_id, some) is None
