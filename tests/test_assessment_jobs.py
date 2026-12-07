"""The job runner and the queue behind it, against the test database."""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment import jobs, pipeline
from agents.assessment.jobs import InProcessRunner
from core.assessments import repository as repo
from core.assessments import tokens
from core.db.models import Assessment, Tenant
from core.ingest.site_crawl import SiteCrawl
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from tests.assessment_helpers import ScriptedStops, config

SM = async_sessionmaker[AsyncSession]
SECRET = "s" * 32


async def set_config(sm: SM, tid: uuid.UUID, status: str = "active", **assessment: Any) -> None:
    data = config(**assessment).model_dump(mode="json")
    async with sm() as s, s.begin():
        await s.execute(update(Tenant).where(Tenant.id == tid).values(config=data, status=status))


@pytest.fixture
async def enabled(sessionmaker: SM, tenant_id: uuid.UUID) -> uuid.UUID:
    await set_config(sessionmaker, tenant_id)
    return tenant_id


@pytest.fixture(autouse=True)
def only_these_tenants(
    monkeypatch: pytest.MonkeyPatch, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    """The runner serves every tenant: keep it off whatever else bv_test holds."""
    real = jobs.list_tenants

    async def mine(session: AsyncSession) -> list[Tenant]:
        return [t for t in await real(session) if t.id in (tenant_id, other_tenant_id)]

    monkeypatch.setattr(jobs, "list_tenants", mine)


async def add(sm: SM, tid: uuid.UUID, **kw: Any) -> uuid.UUID:
    aid = uuid.uuid4()
    async with sm() as s, s.begin():
        await repo.create_assessment(
            s,
            tid,
            assessment_id=aid,
            language="fi",
            url="https://x.test/",
            normalised_domain="x.test",
            industry="other",
            company_size="1-4",
            pain_point="Salainen huoli",
            token_hash=tokens.token_hash(tokens.derive(SECRET, aid, "view")),
            expires_at=datetime.now(UTC) + timedelta(days=7),
            **kw,
        )
    return aid


async def row(sm: SM, tid: uuid.UUID, aid: uuid.UUID) -> Assessment:
    async with sm() as s:
        found = await repo.get_assessment(s, tid, aid)
    assert found is not None
    return found


async def go_stale(sm: SM, aid: uuid.UUID, *, attempts: int = 1) -> None:
    old = datetime.now(UTC) - timedelta(hours=1)
    async with sm() as s, s.begin():
        await s.execute(
            update(Assessment)
            .where(Assessment.id == aid)
            .values(status="analysing", attempts=attempts, heartbeat_at=old)
        )


class Crawl:
    """Finds nothing to read, which ends an assessment as `insufficient` without a model call."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.gate = asyncio.Event()
        self.gate.set()
        self.running = self.most = self.calls = 0

    async def __call__(self, url: str, max_pages: int) -> SiteCrawl:
        self.calls += 1
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await self.gate.wait()
            if self.error:
                raise self.error
            return SiteCrawl(
                url=url,
                cache_key=uuid.uuid4().hex,
                domain="x.test",
                outcome="no_content",
                pages=[],
                failures=[],
                timed_out=False,
                elapsed_s=0.1,
                features=[],
            )
        finally:
            self.running -= 1


def runner(sm: SM, crawl: Crawl, **kw: Any) -> InProcessRunner:
    llm = LLMClient(ScriptedStops(), sm, BudgetGuard(sm), eur_per_usd=0.92)
    return InProcessRunner(sm, lambda: llm, crawl, **kw)


async def settle(r: InProcessRunner) -> None:
    async with asyncio.timeout(20):
        while await r.tick():
            await r.drain()


async def test_claim_takes_the_oldest_once_and_only_the_tenants_own(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    first = await add(sessionmaker, tenant_id)
    second = await add(sessionmaker, tenant_id)
    now = datetime.now(UTC)
    async with sessionmaker() as s, s.begin():
        assert await repo.claim_next(s, other_tenant_id, now=now) is None
    async with sessionmaker() as one, sessionmaker() as two:
        async with one.begin(), two.begin():
            # the first claim is not committed yet: the second must skip its row, not wait
            assert await repo.claim_next(one, tenant_id, now=now) == first
            assert await repo.claim_next(two, tenant_id, now=now) == second
    claimed = await row(sessionmaker, tenant_id, first)
    assert (claimed.status, claimed.attempts) == ("crawling", 1)
    async with sessionmaker() as s, s.begin():
        assert await repo.claim_next(s, tenant_id, now=now) is None


async def test_heartbeat_recovery_and_counts_stay_within_the_tenant(
    sessionmaker: SM, tenant_id: uuid.UUID, other_tenant_id: uuid.UUID
) -> None:
    stale = await add(sessionmaker, tenant_id)
    waiting = await add(sessionmaker, tenant_id)
    await go_stale(sessionmaker, stale)
    now = datetime.now(UTC)
    cutoff = now - timedelta(minutes=2)
    nothing = repo.Recovered([], [])
    async with sessionmaker() as s, s.begin():
        assert not await repo.beat(s, other_tenant_id, stale, now=now)
        assert await repo.recover_stale(s, other_tenant_id, now=now, stale_before=cutoff) == nothing
        assert await repo.count_unfinished(s, other_tenant_id, now=now) == 0
        assert await repo.fail_pending(s, other_tenant_id, now=now) == 0
        assert await repo.count_unfinished(s, tenant_id, now=now) == 2
        # a job of the caller's own is left alone
        mine = await repo.recover_stale(s, tenant_id, now=now, stale_before=cutoff, running=[stale])
        assert mine == nothing
        assert not await repo.beat(s, tenant_id, waiting, now=now)
        assert await repo.beat(s, tenant_id, stale, now=now)
        assert await repo.recover_stale(s, tenant_id, now=now, stale_before=cutoff) == nothing


async def test_a_pending_assessment_is_run(sessionmaker: SM, enabled: uuid.UUID) -> None:
    aid = await add(sessionmaker, enabled)
    await settle(runner(sessionmaker, Crawl()))
    done = await row(sessionmaker, enabled, aid)
    assert (done.status, done.attempts) == ("insufficient", 1)


async def test_a_stale_job_is_retried_once_then_failed(
    sessionmaker: SM, enabled: uuid.UUID
) -> None:
    retried = await add(sessionmaker, enabled)
    given_up = await add(sessionmaker, enabled)
    await go_stale(sessionmaker, retried, attempts=1)
    await go_stale(sessionmaker, given_up, attempts=2)
    crawl = Crawl()
    await settle(runner(sessionmaker, crawl))
    first = await row(sessionmaker, enabled, retried)
    assert (first.status, first.attempts) == ("insufficient", 2)
    second = await row(sessionmaker, enabled, given_up)
    assert (second.status, second.error_code) == ("failed", "interrupted")
    assert second.completed_at is not None and crawl.calls == 1


async def test_a_row_run_by_the_cli_is_never_taken_over(
    sessionmaker: SM, enabled: uuid.UUID
) -> None:
    aid = await add(sessionmaker, enabled, run_by_caller=True)
    crawl = Crawl()
    await runner(sessionmaker, crawl).tick()
    assert (await row(sessionmaker, enabled, aid)).status == "crawling" and crawl.calls == 0
    await go_stale(sessionmaker, aid, attempts=repo.MAX_ATTEMPTS)  # its process died
    await settle(runner(sessionmaker, crawl))
    assert (await row(sessionmaker, enabled, aid)).error_code == "interrupted"
    assert crawl.calls == 0


@pytest.mark.parametrize(("per_tenant", "most"), [(5, 2), (1, 1)])
async def test_at_most_two_jobs_run_and_no_more_than_the_tenant_allows(
    sessionmaker: SM, tenant_id: uuid.UUID, per_tenant: int, most: int
) -> None:
    await set_config(sessionmaker, tenant_id, max_concurrent_jobs=per_tenant)
    ids = [await add(sessionmaker, tenant_id) for _ in range(4)]
    crawl = Crawl()
    crawl.gate.clear()
    r = runner(sessionmaker, crawl)
    await r.tick()
    await r.tick()
    statuses = [(await row(sessionmaker, tenant_id, i)).status for i in ids]
    assert statuses.count("pending") == 4 - most
    crawl.gate.set()
    await settle(r)
    assert crawl.most == most and crawl.calls == 4


async def test_pending_work_of_a_paused_tenant_fails(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    await set_config(sessionmaker, tenant_id, status="paused")
    aid = await add(sessionmaker, tenant_id)
    assert not await runner(sessionmaker, Crawl()).tick()
    done = await row(sessionmaker, tenant_id, aid)
    assert (done.status, done.error_code) == ("failed", "unavailable")


async def test_pending_work_of_a_tenant_without_the_block_fails(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    data = config().model_dump(mode="json")
    data.pop("assessment")
    async with sessionmaker() as s, s.begin():
        await s.execute(update(Tenant).where(Tenant.id == tenant_id).values(config=data))
    aid = await add(sessionmaker, tenant_id)
    assert not await runner(sessionmaker, Crawl()).tick()
    assert (await row(sessionmaker, tenant_id, aid)).status == "failed"


async def test_switching_the_assessment_off_lets_created_work_finish(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    """`enabled: false` stops creation in the API only (ADR-017)."""
    await set_config(sessionmaker, tenant_id, enabled=False)
    aid = await add(sessionmaker, tenant_id)
    await settle(runner(sessionmaker, Crawl()))
    done = await row(sessionmaker, tenant_id, aid)
    assert (done.status, done.attempts) == ("insufficient", 1)


async def test_a_long_stage_keeps_beating(
    sessionmaker: SM, enabled: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "HEARTBEAT_S", 0.05)
    aid = await add(sessionmaker, enabled)
    crawl = Crawl()
    crawl.gate.clear()
    r = runner(sessionmaker, crawl)
    await r.tick()
    await asyncio.sleep(0.1)
    first = (await row(sessionmaker, enabled, aid)).heartbeat_at
    await asyncio.sleep(0.3)
    second = (await row(sessionmaker, enabled, aid)).heartbeat_at
    crawl.gate.set()
    await r.drain()
    assert first is not None and second is not None and second > first


async def test_the_started_loop_runs_kicked_work_and_stops(
    sessionmaker: SM, enabled: uuid.UUID
) -> None:
    r = runner(sessionmaker, Crawl(), poll_s=0.05)
    r.start()
    try:
        await asyncio.sleep(0.2)  # idle now
        aid = await add(sessionmaker, enabled)
        r.kick()
        async with asyncio.timeout(5):
            while (await row(sessionmaker, enabled, aid)).status != "insufficient":  # noqa: ASYNC110
                await asyncio.sleep(0.05)
    finally:
        await r.stop()


@pytest.mark.parametrize("crash", ["in the pipeline", "outside it"])
async def test_no_token_or_form_text_in_job_logs(
    sessionmaker: SM, enabled: uuid.UUID, caplog: pytest.LogCaptureFixture, crash: str
) -> None:
    aid = await add(sessionmaker, enabled)
    secret_texts = [tokens.derive(SECRET, aid, p) for p in ("view", "email", "unsubscribe")]
    secret_texts += [tokens.token_hash(secret_texts[0]), SECRET, "Salainen huoli"]
    error = RuntimeError(" ".join(secret_texts))  # the worst an exception could carry

    def broken() -> LLMClient:
        raise error

    r = (
        runner(sessionmaker, Crawl(error))
        if crash == "in the pipeline"
        else InProcessRunner(sessionmaker, broken, Crawl())
    )
    with caplog.at_level(logging.DEBUG):
        await settle(r)
    done = await row(sessionmaker, enabled, aid)
    assert (done.status, done.error_code) == ("failed", "internal")
    everything = caplog.text + "".join(str(record.__dict__) for record in caplog.records)
    assert str(aid) in everything  # something was logged
    assert not [text for text in secret_texts if text in everything]


async def test_stopping_waits_for_running_jobs_and_claims_no_more(
    sessionmaker: SM, enabled: uuid.UUID
) -> None:
    ids = [await add(sessionmaker, enabled) for _ in range(3)]
    crawl = Crawl()
    crawl.gate.clear()
    r = runner(sessionmaker, crawl, poll_s=0.05)
    r.start()
    async with asyncio.timeout(10):
        while crawl.running < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    stopping = asyncio.create_task(r.stop())
    await asyncio.sleep(0.2)
    assert not stopping.done()
    crawl.gate.set()
    async with asyncio.timeout(10):
        await stopping
    statuses = [(await row(sessionmaker, enabled, i)).status for i in ids]
    assert statuses == ["insufficient", "insufficient", "pending"] and crawl.calls == 2


async def test_a_job_that_outlasts_the_wait_is_cancelled_and_keeps_its_attempt(
    sessionmaker: SM, enabled: uuid.UUID
) -> None:
    aid = await add(sessionmaker, enabled)
    crawl = Crawl()
    crawl.gate.clear()
    r = runner(sessionmaker, crawl, drain_s=0.2)
    await r.tick()
    async with asyncio.timeout(10):
        await r.stop()
    left = await row(sessionmaker, enabled, aid)
    assert (left.status, left.attempts, crawl.running) == ("crawling", 1, 0)
