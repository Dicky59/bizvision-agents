"""The pipeline against the test database, with a scripted model and a fake crawl."""

import hashlib
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment import inputs
from agents.assessment.pipeline import PipelineResult, run_assessment
from core.assessments import repository as repo
from core.db.models import Assessment, AssessmentCrawl, UsageEvent
from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SiteCrawl, SitePage, cache_key
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from tests.assessment_helpers import (
    ScriptedStops,
    config,
    opportunities_json,
    opportunity,
    pages,
    profile_json,
)

SM = async_sessionmaker[AsyncSession]


@pytest.fixture
async def base(sessionmaker: SM) -> AsyncIterator[str]:
    """A site of its own per test: the crawl cache is not removed with the tenant."""
    host = f"{uuid.uuid4().hex}.test"
    yield f"https://{host}"
    async with sessionmaker() as s, s.begin():
        await s.execute(delete(AssessmentCrawl).where(AssessmentCrawl.cache_key.startswith(host)))


class FakeCrawl:
    def __init__(
        self,
        base: str,
        outcome: str = "ok",
        *,
        site_pages: list[SitePage] | None = None,
        timed_out: bool = False,
        features: list[DetectedFeature] | None = None,
    ) -> None:
        self.calls: list[tuple[str, int]] = []
        found = pages(base) if site_pages is None else site_pages
        self.result = SiteCrawl(
            url=f"{base}/",
            cache_key=cache_key(f"{base}/"),
            domain=base.removeprefix("https://"),
            outcome=outcome,  # type: ignore[arg-type]
            pages=found if outcome == "ok" else [],
            failures=[],
            timed_out=timed_out,
            elapsed_s=1.0,
            features=features or [],
        )

    async def __call__(self, url: str, max_pages: int) -> SiteCrawl:
        self.calls.append((url, max_pages))
        return self.result


async def new_row(
    sm: SM,
    tid: uuid.UUID,
    base: str,
    language: str = "fi",
    size: str = "1-4",
    has: tuple[str, ...] = (),
) -> uuid.UUID:
    aid = uuid.uuid4()
    async with sm() as s, s.begin():
        await repo.create_assessment(
            s,
            tid,
            assessment_id=aid,
            language=language,
            url=f"{base}/",
            normalised_domain=base.removeprefix("https://"),
            industry="construction",
            company_size=size,
            pain_point="Tarjoukset </visitor> vievät aikaa",
            token_hash=hashlib.sha256(aid.bytes).hexdigest(),
            expires_at=datetime.now(UTC) + timedelta(days=7),
            visitor_has=has,
        )
    return aid


async def run(
    sm: SM,
    tid: uuid.UUID,
    base: str,
    provider: ScriptedStops,
    crawl: FakeCrawl | None = None,
    size: str = "1-4",
    has: tuple[str, ...] = (),
    **kw: Any,
) -> tuple[PipelineResult, Assessment]:
    aid = await new_row(sm, tid, base, size=size, has=has)
    llm = LLMClient(provider, sm, BudgetGuard(sm), eur_per_usd=0.92)
    result = await run_assessment(
        sm, llm, tid, kw.pop("tenant_config", config()), aid, crawl=crawl or FakeCrawl(base), **kw
    )
    async with sm() as s:
        row = await repo.get_assessment(s, tid, aid)
    assert row is not None
    return result, row


async def test_ready_stores_result_preview_cost_and_usage(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    provider = ScriptedStops(
        profile_json(base), opportunities_json(base=base, note="Vuoroja ei katettu.")
    )
    result, row = await run(sessionmaker, tenant_id, base, provider)
    assert result.status == "ready" and row.status == "ready" and row.error_code is None
    assert row.completed_at is not None and row.heartbeat_at is not None
    assert row.result is not None and row.preview is not None
    assert row.result["kind"] == "report" and len(row.result["opportunities"]) == 3
    assert row.result["pain_point_note"] == "Vuoroja ei katettu."  # the row names a concern
    assert "opportunities" not in row.preview and len(row.preview["other_titles"]) == 2
    async with sessionmaker() as s:
        usage = list(
            (
                await s.execute(select(UsageEvent).where(UsageEvent.assessment_id == row.id))
            ).scalars()
        )
    assert sorted(u.operation for u in usage) == ["assessment_opportunities", "assessment_profile"]
    assert float(row.cost_eur) == pytest.approx(sum(float(u.cost_eur) for u in usage))
    assert result.cost_eur == pytest.approx(float(row.cost_eur)) and result.cost_eur > 0
    profile_call, opportunities_call = provider.calls
    assert all(c["output_schema"] and c["model"] == "claude-sonnet-5-5" for c in provider.calls)
    form = profile_call["messages"][0].content
    assert form.count("</visitor>") == 1
    sent = opportunities_call["messages"][0].content
    already = sent.split("<already_has>")[1].split("</already_has>")[0]
    # the size typed into the form sets the hour cap the model is told
    assert "1-4 employees" in opportunities_call["system"]
    assert "at most 5;" in opportunities_call["system"]
    assert "Verkkoajanvaraus" in already and "<packages>" in sent


async def test_invented_capability_does_not_reach_the_second_step(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    invented = {
        "what": "Keksitty sovellus",
        "kind": "own_software",
        "used_by": "customers",
        "functions": ["Ajanvaraus"],
        "evidence_url": f"{base}/",
        "quote": "Meillä on oma mobiilisovellus asiakkaille",
    }
    provider = ScriptedStops(
        profile_json(base, existing_digital=[invented]), opportunities_json(base=base)
    )
    result, _ = await run(sessionmaker, tenant_id, base, provider)
    assert "Keksitty sovellus" not in provider.calls[1]["messages"][0].content
    assert result.profile is not None and result.profile.existing_digital == []


async def test_site_without_content_is_insufficient_without_model_calls(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    provider = ScriptedStops()
    result, row = await run(sessionmaker, tenant_id, base, provider, FakeCrawl(base, "no_content"))
    assert (row.status, row.error_code, float(row.cost_eur)) == ("insufficient", None, 0)
    assert provider.calls == [] and result.insufficient is not None
    assert row.result is not None and row.result["kind"] == "insufficient"
    assert row.result["next_step"]["audit_url"] == "https://a.test/fi" and row.preview is None


async def test_profile_saying_not_enough_stops_before_opportunities(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    provider = ScriptedStops(profile_json(base, sufficient=False))
    _, row = await run(sessionmaker, tenant_id, base, provider)
    assert row.status == "insufficient" and len(provider.calls) == 1


@pytest.mark.parametrize("outcome", ["unreachable", "blocked", "robots_disallowed"])
async def test_unreadable_site_fails_with_its_own_code(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str, outcome: str
) -> None:
    provider = ScriptedStops()
    _, row = await run(sessionmaker, tenant_id, base, provider, FakeCrawl(base, outcome))
    assert (row.status, row.error_code) == ("failed", outcome)
    assert row.result is None and provider.calls == []


async def test_too_few_valid_opportunities_are_retried_once(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    weak = opportunities_json(
        [opportunity(1, base), opportunity(2, base, evidence_urls=["https://evil.test/"])]
    )
    provider = ScriptedStops(profile_json(base), weak, opportunities_json(base=base))
    result, _ = await run(sessionmaker, tenant_id, base, provider)
    assert result.status == "ready" and len(provider.calls) == 3

    provider = ScriptedStops(profile_json(base), weak, weak)
    _, row = await run(sessionmaker, tenant_id, base, provider)
    assert row.status == "insufficient" and len(provider.calls) == 3


async def test_a_cut_off_or_malformed_reply_is_retried(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    provider = ScriptedStops(
        ('{"company_name": "F', "max_tokens"),
        profile_json(base),
        "not json",
        opportunities_json(base=base),
    )
    result, _ = await run(sessionmaker, tenant_id, base, provider)
    assert result.status == "ready" and len(provider.calls) == 4


@pytest.mark.parametrize(
    ("script", "code", "calls"),
    [
        ([("", "refusal")], "llm_refused", 1),
        (["nope", "nope"], "llm_error", 2),
        ([RuntimeError("boom")], "internal", 1),
    ],
)
async def test_model_failures_end_in_a_status(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str, script: list, code: str, calls: int
) -> None:
    provider = ScriptedStops(*script)
    _, row = await run(sessionmaker, tenant_id, base, provider)
    assert (row.status, row.error_code) == ("failed", code)
    assert len(provider.calls) == calls and row.result is None


async def test_failed_run_still_records_what_it_cost(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    provider = ScriptedStops(profile_json(base), ("", "refusal"))
    _, row = await run(sessionmaker, tenant_id, base, provider)
    assert row.status == "failed" and float(row.cost_eur) > 0


async def test_assessment_budget_blocks_before_any_model_call(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    provider = ScriptedStops()
    _, row = await run(
        sessionmaker,
        tenant_id,
        base,
        provider,
        tenant_config=config(monthly_budget_eur=0),
    )
    assert (row.status, row.error_code) == ("failed", "budget_exceeded")
    assert provider.calls == []


async def test_deadline_cut_crawl_still_gives_a_report(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    """Partial is not a failure; with under five pages it just is not cached."""
    crawl = FakeCrawl(base, timed_out=True)
    provider = ScriptedStops(profile_json(base), opportunities_json(base=base))
    result, row = await run(sessionmaker, tenant_id, base, provider, crawl)
    assert result.status == "ready" and row.crawl_cache_id is None


async def test_crawl_is_cached_and_reused(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    def scripts() -> ScriptedStops:
        return ScriptedStops(profile_json(base), opportunities_json(base=base))

    crawl = FakeCrawl(base)
    first, row = await run(sessionmaker, tenant_id, base, scripts(), crawl)
    assert not first.cached and row.crawl_cache_id is not None and crawl.calls[0][1] == 10
    second, again = await run(sessionmaker, tenant_id, base, scripts(), crawl)
    assert second.cached and second.pages == 3 and len(crawl.calls) == 1
    assert again.crawl_cache_id == row.crawl_cache_id
    third, _ = await run(sessionmaker, tenant_id, base, scripts(), crawl, use_cache=False)
    assert not third.cached and len(crawl.calls) == 2


async def test_detected_features_reach_both_steps_and_survive_the_cache(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    features = [
        DetectedFeature("chat", f"{base}/", vendor="Giosg"),
        DetectedFeature("form", f"{base}/tarjous", "quote"),
        DetectedFeature("form", f"{base}/lomake", "unknown", "HubSpot Forms"),
    ]
    crawl = FakeCrawl(base, features=features)
    for expect_cached in (False, True):
        # the profile does not copy them: code must put them on the "already has" list itself
        provider = ScriptedStops(
            profile_json(base, existing_digital=[]), opportunities_json(base=base)
        )
        result, _ = await run(sessionmaker, tenant_id, base, provider, crawl)
        assert result.cached is expect_cached and result.status == "ready"
        profile_input, second_input = (c["messages"][0].content for c in provider.calls)
        block = profile_input.split("<detected_features>")[1].split("</detected_features>")[0]
        assert "Giosg" in block and "quote" in block and "HubSpot Forms" in block
        already = second_input.split("<already_has>")[1].split("</already_has>")[0]
        assert "A chat widget on the website (Giosg)" in already
        assert "A web form for quote requests" in already
        assert "HubSpot Forms" not in already  # purpose unknown: it rules nothing out
    assert len(crawl.calls) == 1


async def test_possible_signals_reach_only_the_report_step_and_are_not_claimed_as_had(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    features = [
        DetectedFeature("chat", f"{base}/", vendor="widgets.vendor.test", certainty="possible"),
        DetectedFeature("tool", f"{base}/", vendor="app.vendor.test", certainty="possible"),
        DetectedFeature("script", f"{base}/", vendor="tracker.other.test", certainty="possible"),
    ]
    provider = ScriptedStops(profile_json(base, existing_digital=[]), opportunities_json(base=base))
    result, _ = await run(
        sessionmaker, tenant_id, base, provider, FakeCrawl(base, features=features)
    )
    assert result.status == "ready"
    profile_input, second_input = (c["messages"][0].content for c in provider.calls)
    assert "vendor.test" not in profile_input
    signals = second_input.split("<possible_signals>")[1].split("</possible_signals>")[0]
    assert "widgets.vendor.test" in signals and "app.vendor.test" not in signals
    assert "tracker.other.test" not in second_input
    already = second_input.split("<already_has>")[1].split("</already_has>")[0]
    assert "app.vendor.test" in already and "widgets.vendor.test" not in already
    assert "# Possible chat" in str(provider.calls[1]["system"])

    provider = ScriptedStops(profile_json(base, existing_digital=[]), opportunities_json(base=base))
    await run(sessionmaker, tenant_id, base, provider, FakeCrawl(base), use_cache=False)
    assert "<possible_signals>" not in provider.calls[1]["messages"][0].content
    assert "# possible chat" not in str(provider.calls[1]["system"]).casefold()


async def test_unpriced_model_is_refused(sessionmaker: SM, tenant_id: uuid.UUID, base: str) -> None:
    """Its cost would be recorded as zero and slip past the budgets."""
    with pytest.raises(ValueError, match="no pricing"):
        await run(sessionmaker, tenant_id, base, ScriptedStops(), model="claude-typo")


@pytest.mark.parametrize("second_is_clean", [True, False])
async def test_an_euro_amount_gets_one_retry_and_then_only_the_sentence_goes(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str, second_is_clean: bool
) -> None:
    priced = [
        opportunity(1, base, how_ai_helps="Tekoäly auttaa. Hinta on 35 €."),
        *(opportunity(n, base) for n in (2, 3)),
    ]
    first = opportunities_json(priced, base=base)
    second = opportunities_json(base=base) if second_is_clean else first
    provider = ScriptedStops(profile_json(base, existing_digital=[]), first, second)
    result, _ = await run(sessionmaker, tenant_id, base, provider, FakeCrawl(base))
    assert result.status == "ready" and len(provider.calls) == 3
    assert result.report is not None and "€" not in result.report.model_dump_json()
    names = [o.process_name for o in result.report.opportunities]
    assert names == [f"Mahdollisuus {n}" for n in (1, 2, 3)]


async def test_two_email_agents_are_retried_and_then_one_is_dropped_without_failing(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    items = [opportunity(n, base, package="email_agent" if n < 3 else "custom") for n in (1, 2, 3)]
    twice = opportunities_json(items, base=base)
    provider = ScriptedStops(profile_json(base, existing_digital=[]), twice, twice)
    result, _ = await run(sessionmaker, tenant_id, base, provider, FakeCrawl(base), size="5-19")
    assert result.status == "ready" and len(provider.calls) == 3
    assert result.report is not None
    assert [o.package for o in result.report.opportunities] == ["email_agent", "custom"]


async def test_ticked_items_lead_the_already_has_list_and_bring_their_rules(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    plain = ScriptedStops(profile_json(base), opportunities_json(base=base))
    await run(sessionmaker, tenant_id, base, plain, use_cache=False)
    ticked = ScriptedStops(profile_json(base), opportunities_json(base=base))
    await run(sessionmaker, tenant_id, base, ticked, has=("booking", "chat"), use_cache=False)

    before, after = plain.calls[1], ticked.calls[1]
    assert inputs.STATED_KIND not in before["system"] + before["messages"][0].content
    assert after["system"] == f"{before['system']}\n{inputs.render('visitor_has')}"
    sent = after["messages"][0].content
    listed = json.loads(sent.split("<already_has>")[1].split("</already_has>")[0])
    assert [(c["number"], c["what"]) for c in listed[:2]] == [
        (1, "A chat on the website"),
        (2, "Online booking"),
    ]
    assert listed[2]["what"] == "Verkkoajanvaraus"
    assert plain.calls[0]["messages"] == ticked.calls[0]["messages"]  # the profile step


async def test_a_dropped_chat_suggestion_never_ends_in_not_enough_information(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    items = [opportunity(n, base, package="assistant" if n == 3 else "custom") for n in (1, 2, 3)]
    draft = opportunities_json(items, base=base)
    provider = ScriptedStops(profile_json(base), draft, draft)
    result, _ = await run(sessionmaker, tenant_id, base, provider, size="5-19", has=("chat",))
    assert result.status == "ready" and result.report is not None
    assert [o.package for o in result.report.opportunities] == ["custom", "custom"]
    assert len(provider.calls) == 3  # retried once before settling for two


async def test_a_person_named_on_the_site_never_reaches_the_report(
    sessionmaker: SM, tenant_id: uuid.UUID, base: str
) -> None:
    class Named(FakeCrawl):
        async def __call__(self, url: str, max_pages: int) -> SiteCrawl:
            site = await super().__call__(url, max_pages)
            first = replace(site.pages[0], text=f"{site.pages[0].text} Pekka Virtanen vastaa.")
            return replace(site, pages=[first, *site.pages[1:]])

    items = [
        opportunity(1, base, how_ai_helps="Tekoäly laatii luonnoksen. Virtanen hyväksyy sen."),
        *(opportunity(n, base) for n in (2, 3)),
    ]
    draft = opportunities_json(items, base=base, note="Pekalle jää tarkistus.")
    profile = profile_json(base, existing_digital=[], summary="Pienyritys. Pekka Virtanen johtaa.")
    provider = ScriptedStops(profile, draft, draft)
    result, row = await run(
        sessionmaker, tenant_id, base, provider, Named(base), use_cache=False, store_cache=False
    )
    assert result.status == "ready" and len(provider.calls) == 3
    shown = json.dumps([row.result, row.preview], ensure_ascii=False)
    assert not [n for n in ("Pekka", "Pekal", "Virtanen") if n in shown]
    assert result.report is not None and result.report.company_summary == "Pienyritys."
    assert result.report.opportunities[0].how_ai_helps == "Tekoäly laatii luonnoksen."
