"""crawl -> profile -> opportunities -> validate -> store, for one committed assessment row.

The row carries the inputs and the progress, so a later job runner can restart from it. It must
be committed before this runs: every usage row refers to it.
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment import steps, validate
from agents.assessment.inputs import Visitor
from agents.assessment.llm_call import CallContext, InvalidOutput, ModelRefused
from agents.assessment.schemas import NotEnoughInformation, Preview, Profile, Report
from core.assessments import crawl_cache
from core.assessments import repository as repo
from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SiteCrawl, SitePage, cache_key
from core.llm.client import LLMClient
from core.llm.errors import BudgetExceeded
from core.llm.pricing import get_model_info
from core.tenants.config import Lang, TenantConfig

log = logging.getLogger(__name__)

SessionMaker = async_sessionmaker[AsyncSession]
HEARTBEAT_S = 20.0  # the job runner calls a job dead after several missed ones
# (url, max_pages) -> the crawl; the caller supplies the HTTP client and resolver
Crawl = Callable[[str, int], Awaitable[SiteCrawl]]


@dataclass(frozen=True)
class PipelineResult:
    status: repo.Status  # ready, insufficient or failed
    error_code: str | None = None
    report: Report | None = None
    preview: Preview | None = None
    insufficient: NotEnoughInformation | None = None
    profile: Profile | None = None  # for the operator; never shown to the visitor
    pages: int = 0
    cached: bool = False
    cost_eur: float = 0.0


class _Failed(Exception):
    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


class _Run:
    def __init__(self, sessionmaker: SessionMaker, tenant_id: uuid.UUID, aid: uuid.UUID) -> None:
        self.sm, self.tenant_id, self.assessment_id = sessionmaker, tenant_id, aid

    async def status(self, status: repo.Status, error_code: str | None = None) -> None:
        async with self.sm() as s, s.begin():
            now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
            await repo.set_status(
                s, self.tenant_id, self.assessment_id, status, now=now, error_code=error_code
            )

    @contextlib.asynccontextmanager
    async def heartbeat(self) -> AsyncIterator[None]:
        """Beat while the stages run: status changes alone would not show a long one as alive."""

        async def loop() -> None:
            while True:
                await asyncio.sleep(HEARTBEAT_S)
                try:
                    async with self.sm() as s, s.begin():
                        now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
                        await repo.beat(s, self.tenant_id, self.assessment_id, now=now)
                except Exception as e:  # a missed beat must not end the job
                    log.warning(
                        "assessment %s heartbeat failed: %s", self.assessment_id, type(e).__name__
                    )

        task = asyncio.create_task(loop())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def pages(
        self, url: str, max_pages: int, crawl: Crawl, *, use_cache: bool, store_cache: bool
    ) -> tuple[list[SitePage], list[DetectedFeature], bool]:
        """The site's pages and features, from the cache or a new crawl, and whether it was
        the cache. No pages: the site says nothing."""
        key = cache_key(url)
        if use_cache:
            async with self.sm() as s, s.begin():
                now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
                hit = await crawl_cache.get_fresh(s, key, max_pages=max_pages, now=now)
                if hit is not None:
                    await repo.link_crawl(s, self.tenant_id, self.assessment_id, hit.id)
                    pages = [SitePage(**page) for page in hit.pages][:max_pages]
                    return pages, [DetectedFeature(**f) for f in hit.features], True
        site = await crawl(url, max_pages)
        if site.outcome == "no_content":
            return [], [], False
        if site.outcome != "ok":
            raise _Failed(site.outcome)  # we could not read it: not the same as an empty site
        if store_cache and site.cacheable:
            async with self.sm() as s, s.begin():
                now = (await s.execute(select(func.clock_timestamp()))).scalar_one()
                crawl_id = await crawl_cache.upsert(
                    s,
                    key,
                    normalised_domain=site.domain,
                    pages=[asdict(page) for page in site.pages],
                    features=[asdict(f) for f in site.features],
                    max_pages=max_pages,  # the limit asked for, or later reads would miss
                    now=now,
                )
                await repo.link_crawl(s, self.tenant_id, self.assessment_id, crawl_id)
        return site.pages, site.features, False


async def run_assessment(
    sessionmaker: SessionMaker,
    llm: LLMClient,
    tenant_id: uuid.UUID,
    config: TenantConfig,
    assessment_id: uuid.UUID,
    *,
    crawl: Crawl,
    model: str | None = None,
    use_cache: bool = True,
    store_cache: bool = True,
) -> PipelineResult:
    """Evals pass both cache flags as False: their frozen pages must neither be read from the
    live crawl cache nor written into it under real addresses."""
    settings = config.assessment
    if settings is None:
        raise ValueError("the tenant has no assessment config")
    model = model or settings.model
    if get_model_info(model) is None:
        # its calls would be priced at zero and slip past both budgets
        raise ValueError(f"no pricing for model '{model}'")
    async with sessionmaker() as s:
        row = await repo.get_assessment(s, tenant_id, assessment_id)
    if row is None:
        raise ValueError("assessment not found")
    language = cast(Lang, row.language)
    visitor = Visitor(row.industry, row.company_size, row.pain_point, tuple(row.visitor_has or ()))
    ctx = CallContext(
        llm=llm,
        tenant_id=tenant_id,
        assessment_id=assessment_id,
        model=model,
        monthly_budget_eur=config.limits.monthly_budget_eur,
        assessment_budget_eur=settings.monthly_budget_eur,
    )
    run = _Run(sessionmaker, tenant_id, assessment_id)

    profile: Profile | None = None
    report: Report | None = None
    pages: list[SitePage] = []
    features: list[DetectedFeature] = []
    cached = False
    error_code: str | None = None
    try:
        async with run.heartbeat():
            await run.status("crawling")
            pages, features, cached = await run.pages(
                row.url, settings.max_pages, crawl, use_cache=use_cache, store_cache=store_cache
            )
            if pages:
                await run.status("analysing")
                profile = await steps.profile_company(ctx, pages, features, visitor, language)
                if profile.sufficient:
                    await run.status("writing")
                    report = await steps.write_report(
                        ctx, profile, pages, features, visitor, settings, language
                    )
    except _Failed as e:
        error_code = e.error_code
    except BudgetExceeded:
        error_code = "budget_exceeded"
    except ModelRefused:
        error_code = "llm_refused"
    except InvalidOutput:
        error_code = "llm_error"
    except Exception as e:  # a job must end in a status, whatever broke
        # the type only: messages can quote page text or form input
        log.error("assessment %s failed: %s", assessment_id, type(e).__name__)
        error_code = "llm_error" if type(e).__module__.startswith("anthropic") else "internal"

    preview = validate.preview_of(report) if report else None
    insufficient = (
        None if report or error_code else validate.not_enough_information(settings, language)
    )
    status: repo.Status = "failed" if error_code else "ready" if report else "insufficient"
    stored = report or insufficient
    async with sessionmaker() as s, s.begin():
        if stored is not None:
            await repo.save_result(
                s,
                tenant_id,
                assessment_id,
                result=stored.model_dump(mode="json"),
                preview=preview.model_dump(mode="json") if preview else None,
            )
        cost = await repo.refresh_cost(s, tenant_id, assessment_id)
    await run.status(status, error_code)
    log.info("assessment %s: %s %s", assessment_id, status, error_code or "")
    return PipelineResult(
        status=status,
        error_code=error_code,
        report=report,
        preview=preview,
        insufficient=insufficient,
        profile=profile,
        pages=len(pages),
        cached=cached,
        cost_eur=cost,
    )
