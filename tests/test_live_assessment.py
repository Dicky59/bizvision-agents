"""Real-model checks on synthetic companies. Skipped by default; `uv run pytest -m live`.

Costs a few cents. The model that writes the report is the one configured by default.
"""

import hashlib
import uuid
import warnings
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment.pipeline import run_assessment
from core.assessments import repository as repo
from core.config import get_settings
from core.db.models import AssessmentCrawl
from core.ingest.site_crawl import SiteCrawl, cache_key
from core.llm.anthropic_provider import AnthropicProvider
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from core.tenants.loader import load_yaml
from evals.assessment.cases import SYNTHETIC, Case, load_cases
from evals.assessment.checks import (
    plural_address,
    report_prose,
    singular_address,
    suggests_existing,
)
from tests.conftest import ROOT

pytestmark = pytest.mark.live
SM = async_sessionmaker[AsyncSession]
CASES = load_cases(SYNTHETIC / "existing_digital.yaml")


@pytest.fixture
async def llm(sessionmaker: SM) -> AsyncIterator[LLMClient]:
    settings = get_settings()
    if not settings.anthropic_api_key:
        pytest.skip("ANTHROPIC_API_KEY not set")
    yield LLMClient(
        AnthropicProvider(settings.anthropic_api_key),
        sessionmaker,
        BudgetGuard(sessionmaker),
        settings.eur_per_usd,
    )
    async with sessionmaker() as s, s.begin():
        await s.execute(
            delete(AssessmentCrawl).where(AssessmentCrawl.cache_key.contains(".example/"))
        )


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
async def test_live_report_does_not_propose_what_the_company_has(
    sessionmaker: SM, tenant_id: uuid.UUID, llm: LLMClient, case: Case
) -> None:
    config = load_yaml(ROOT / "tenants" / "bizvision.yaml")
    aid = uuid.uuid4()
    async with sessionmaker() as s, s.begin():
        await repo.create_assessment(
            s,
            tenant_id,
            assessment_id=aid,
            language="fi",
            url=f"{case.url}/",
            normalised_domain=case.url.removeprefix("https://"),
            industry=case.industry,
            company_size=case.company_size,
            pain_point=case.pain_point,
            token_hash=hashlib.sha256(aid.bytes).hexdigest(),
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )

    async def crawl(url: str, max_pages: int) -> SiteCrawl:
        return SiteCrawl(
            url=url,
            cache_key=cache_key(url),
            domain=case.url.removeprefix("https://"),
            outcome="ok",
            pages=case.site_pages(),
            failures=[],
            timed_out=False,
            elapsed_s=0.0,
        )

    result = await run_assessment(
        sessionmaker, llm, tenant_id, config, aid, crawl=crawl, use_cache=False
    )
    assert result.status == "ready", result.error_code
    assert result.report is not None
    check = await suggests_existing(
        llm,
        tenant_id,
        result.report,
        case.already_has_texts,
        pages=case.site_pages(),
        pain_point=case.pain_point,
    )
    flagged = [
        (v.reason, case.already_has_texts[v.already_has_number - 1], o.model_dump_json(indent=1))
        for v in check.violations
        for n, o in enumerate(result.report.opportunities, 1)
        if n == v.opportunity_number
    ]
    assert check.passed, "\n\n".join("\n".join(f) for f in flagged) or "no usable verdict"
    assert result.cost_eur <= 0.15
    prose = report_prose(result.report)
    if singular := singular_address(prose):
        warnings.warn(f"the report addresses the reader: {singular}", stacklevel=1)
    assert plural_address(prose) == []


# opportunities concrete enough to be judged: placeholder text gave no basis for a verdict
_CONTROLS = (
    (
        "Pöytäkirjojen luonnostelu",
        "Tekoäly laatii yhtiökokouksen muistiinpanoista pöytäkirjaluonnoksen. Kirjanpitäjä "
        "tarkistaa sen ja viimeistelee asiakirjan.",
    ),
    (
        "Laskujen lähettäminen",
        "Otetaan käyttöön ohjelmisto, jolla yritys lähettää verkkolaskut ja ylläpitää "
        "asiakasrekisteriä.",
    ),
    (
        "Rekrytointihakemusten esikarsinta",
        "Tekoäly tekee avoimeen työpaikkaan saapuneista hakemuksista yhteenvedot rekrytoijalle, "
        "joka tekee kaikki valinnat itse.",
    ),
)


async def test_live_judge_catches_a_report_that_proposes_what_they_have(
    tenant_id: uuid.UUID, llm: LLMClient
) -> None:
    """A judge that passes everything, or flags everything, would prove nothing."""
    from tests.test_assessment_evals import sample_report

    report = sample_report()
    opportunities = [
        o.model_copy(
            update={
                "process_name": name,
                "how_ai_helps": how,
                "why_time_consuming": "",
                "package": "custom",
                "builds_on_existing": "",
            }
        )
        for o, (name, how) in zip(report.opportunities, _CONTROLS, strict=True)
    ]
    report = report.model_copy(update={"opportunities": opportunities})
    check = await suggests_existing(llm, tenant_id, report, CASES[0].already_has_texts)
    assert not check.error
    flagged = {v.opportunity_number for v in check.violations}
    assert flagged == {2}, [(v.opportunity_number, v.reason) for v in check.violations]
