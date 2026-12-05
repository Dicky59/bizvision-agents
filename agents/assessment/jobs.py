"""The background job runner: pending assessments are run here, at most `max_jobs` at once.

One process (ADR-008). The database is the queue, so work survives a restart: a job whose
heartbeat stopped is run once more, then marked failed. The database is only polled while there
is unfinished work; idle, the runner waits for `kick` and lets Neon sleep (ADR-001).
Behind `JobRunner`, so that a separate worker can replace it.
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy import func, select

from agents.assessment.pipeline import Crawl, SessionMaker, run_assessment
from core.assessments import repository as repo
from core.db.models import Tenant
from core.llm.client import LLMClient
from core.tenants.config import TenantConfig
from core.tenants.repository import list_tenants

log = logging.getLogger(__name__)

MAX_JOBS = 2
POLL_S = 15.0
STALE_AFTER = timedelta(seconds=120)


class JobRunner(Protocol):
    def start(self) -> None: ...

    def kick(self) -> None:
        """There is a new pending assessment."""
        ...

    async def stop(self) -> None: ...


def _config(tenant: Tenant) -> TenantConfig | None:
    try:
        return TenantConfig.model_validate(tenant.config)
    except ValidationError:
        log.error("tenant %s: stored config is invalid", tenant.id)
        return None


class InProcessRunner:
    def __init__(
        self,
        sessionmaker: SessionMaker,
        make_llm: Callable[[], LLMClient],
        crawl: Crawl,
        *,
        max_jobs: int = MAX_JOBS,
        poll_s: float = POLL_S,
        stale_after: timedelta = STALE_AFTER,
    ) -> None:
        self._sm = sessionmaker
        self._make_llm = make_llm
        self._crawl = crawl
        self._max_jobs = max_jobs
        self._poll_s = poll_s
        self._stale_after = stale_after
        self._wake = asyncio.Event()
        self._loop: asyncio.Task[None] | None = None
        # assessment id -> (tenant id, task)
        self._jobs: dict[uuid.UUID, tuple[uuid.UUID, asyncio.Task[None]]] = {}

    def start(self) -> None:
        if self._loop is None:
            self._loop = asyncio.create_task(self._run())

    def kick(self) -> None:
        self._wake.set()

    async def stop(self) -> None:
        """Cancel what runs. Those rows stay in progress and are recovered after a restart."""
        tasks = [task for _, task in self._jobs.values()]
        if self._loop is not None:
            tasks.append(self._loop)
            self._loop = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def drain(self) -> None:
        """Wait for the jobs started so far (tests)."""
        await asyncio.gather(*(task for _, task in list(self._jobs.values())))

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            try:
                busy = await self.tick()
            except Exception as e:  # the database may be away: try again
                log.error("job runner: %s", type(e).__name__)
                busy = True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll_s if busy else None)

    async def _now(self) -> datetime:
        async with self._sm() as s:
            return (await s.execute(select(func.clock_timestamp()))).scalar_one()

    async def tick(self) -> bool:
        """Recover stale jobs and start pending ones. True while unfinished work remains."""
        async with self._sm() as s:
            tenants = await list_tenants(s)
        unfinished = 0
        for tenant in tenants:
            unfinished += await self._tick_tenant(tenant)
        return unfinished > 0 or bool(self._jobs)

    async def _tick_tenant(self, tenant: Tenant) -> int:
        """The tenant's unfinished assessments, after recovering and starting what it can."""
        now = await self._now()
        async with self._sm() as s, s.begin():
            recovered = await repo.recover_stale(
                s,
                tenant.id,
                now=now,
                stale_before=now - self._stale_after,
                running=list(self._jobs),
            )
            for assessment_id in recovered.failed:
                await repo.refresh_cost(s, tenant.id, assessment_id)
        for assessment_id in recovered.requeued:
            log.warning("assessment %s: stale, queued again", assessment_id)
        for assessment_id in recovered.failed:
            log.warning("assessment %s: stale, marked failed", assessment_id)

        async with self._sm() as s:
            waiting = await repo.count_unfinished(s, tenant.id, now=now)
        if not waiting:
            return 0
        config = _config(tenant)
        if config is None:
            return 0  # left waiting; a corrected config is picked up at the next kick or start
        settings = config.assessment
        if tenant.status != "active" or settings is None or not settings.enabled:
            async with self._sm() as s, s.begin():
                await repo.fail_pending(s, tenant.id, now=now)
        else:
            while (
                len(self._jobs) < self._max_jobs
                and sum(owner == tenant.id for owner, _ in self._jobs.values())
                < settings.max_concurrent_jobs
            ):
                async with self._sm() as s, s.begin():
                    claimed = await repo.claim_next(s, tenant.id, now=now)
                if claimed is None:
                    break
                task = asyncio.create_task(self._job(tenant.id, config, claimed))
                self._jobs[claimed] = (tenant.id, task)
        async with self._sm() as s:
            return await repo.count_unfinished(s, tenant.id, now=now)

    async def _job(
        self, tenant_id: uuid.UUID, config: TenantConfig, assessment_id: uuid.UUID
    ) -> None:
        try:
            await run_assessment(
                self._sm,
                self._make_llm(),
                tenant_id,
                config,
                assessment_id,
                crawl=self._crawl,
            )
        except Exception as e:  # the type only: messages can quote form input or links
            log.error("assessment %s: job crashed: %s", assessment_id, type(e).__name__)
            await self._mark_crashed(tenant_id, assessment_id)
        finally:
            self._jobs.pop(assessment_id, None)
            self._wake.set()  # a slot is free

    async def _mark_crashed(self, tenant_id: uuid.UUID, assessment_id: uuid.UUID) -> None:
        try:
            now = await self._now()
            async with self._sm() as s, s.begin():
                await repo.set_status(
                    s, tenant_id, assessment_id, "failed", now=now, error_code="internal"
                )
                await repo.refresh_cost(s, tenant_id, assessment_id)
        except Exception as e:  # the heartbeat has stopped, so recovery will pick it up
            log.error("assessment %s: not marked failed: %s", assessment_id, type(e).__name__)
