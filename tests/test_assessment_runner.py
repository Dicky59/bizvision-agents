"""The eval runner with a scripted model: no network, the test database. All sites invented."""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment.schemas import Report
from core.db.models import AssessmentCrawl, UsageEvent
from core.ingest.site_crawl import SiteCrawl, cache_key
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from core.llm.errors import BudgetExceeded
from evals.assessment import run_report, snapshots
from evals.assessment.cases import SYNTHETIC, AlreadyHas, Case
from evals.assessment.report_checks import check_result, warnings_for
from evals.assessment.runner import (
    RunOutcome,
    capped_config,
    is_fatal,
    load_all,
    run_evals,
    run_ids,
    select_cases,
    site_for,
)
from tests.assessment_helpers import (
    ScriptedStops,
    config,
    opportunities_json,
    opportunity,
    pages,
    profile_json,
)
from tests.test_assessment_evals import sample_report, verdict

SM = async_sessionmaker[AsyncSession]


class ApiError(Exception):
    def __init__(self, status_code: int, message: str = "no") -> None:
        super().__init__(message)
        self.status_code = status_code


def case(case_id: str = "a", **fields: Any) -> Case:
    base = f"https://{case_id}.test"
    data: dict[str, Any] = {
        "id": case_id,
        "url": base,
        "industry": "construction",
        "company_size": "5-19",
        "pages": [{"url": p.url, "title": p.title, "text": p.text} for p in pages(base)],
    }
    return Case.model_validate(data | fields)


def report_script(case_id: str = "a", **kwargs: Any) -> list[str]:
    base = f"https://{case_id}.test"
    return [profile_json(base), opportunities_json(base=base, **kwargs)]


async def evaluate(
    sm: SM, tid: uuid.UUID, cases: list[Case], provider: ScriptedStops, tmp_path: Path, **kw: Any
) -> RunOutcome:
    return await run_evals(
        cases,
        sessionmaker=sm,
        make_llm=lambda: LLMClient(provider, sm, BudgetGuard(sm), 0.92),
        tenant_id=tid,
        config=config(),
        snapshot_dir=tmp_path,
        eur_per_usd=0.92,
        **kw,
    )


# ---------------------------------------------------------------- choosing cases


def test_holdout_runs_only_when_asked_for_by_flag() -> None:
    cases = [case("a"), case("held", holdout=True)]
    assert [c.id for c in select_cases(cases, [], False)] == ["a"]
    assert [c.id for c in select_cases(cases, [], True)] == ["a", "held"]
    assert [c.id for c in select_cases(cases, ["held"], True)] == ["held"]
    with pytest.raises(ValueError, match="--include-holdout"):
        select_cases(cases, ["held"], False)
    with pytest.raises(ValueError, match="unknown"):
        select_cases(cases, ["nope"], False)


def test_load_all_reads_synthetic_and_local_and_refuses_a_shared_id(tmp_path: Path) -> None:
    synthetic = [c.id for c in load_all(tmp_path / "none.yaml")]
    assert "accounting-with-own-software" in synthetic and len(synthetic) == 6
    local = tmp_path / "cases.yaml"
    entry = {"id": synthetic[0], "url": "https://x.test", "industry": "it", "company_size": "1-4"}
    local.write_text(yaml.safe_dump([entry]), encoding="utf-8")
    with pytest.raises(ValueError, match="used twice"):
        load_all(local, SYNTHETIC)


def real_case(tmp_path: Path, case_id: str = "real") -> Case:
    url = f"https://{case_id}.test/"
    crawl = SiteCrawl(
        url=url,
        cache_key=cache_key(url),
        domain=f"{case_id}.test",
        outcome="ok",
        pages=pages(url.rstrip("/")),
        failures=[],
        timed_out=False,
        elapsed_s=4.5,
    )
    snapshots.save(tmp_path, snapshots.from_crawl(case_id, crawl, datetime.now(UTC)))
    return case(case_id, pages=[])


def test_a_real_case_needs_its_own_snapshot(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no snapshot for 'real'"):
        site_for(case("real", pages=[]), tmp_path)
    site, crawl_seconds = site_for(real_case(tmp_path), tmp_path)
    assert len(site.pages) == 3 and crawl_seconds == 4.5
    (tmp_path / "other.json").write_bytes((tmp_path / "real.json").read_bytes())
    with pytest.raises(ValueError, match="snapshot of 'real'"):
        site_for(case("other", pages=[]), tmp_path)


def test_repeats_go_round_all_cases() -> None:
    ids = [run_id for _, _, run_id in run_ids([case("a"), case("b")], 2)]
    assert ids == ["a-r1", "b-r1", "a-r2", "b-r2"]
    assert [run_id for _, _, run_id in run_ids([case("a")], 1)] == ["a"]


# ---------------------------------------------------------------- running


@pytest.fixture
async def clean_cache(sessionmaker: SM) -> AsyncIterator[None]:
    yield
    async with sessionmaker() as s, s.begin():
        await s.execute(delete(AssessmentCrawl).where(AssessmentCrawl.cache_key.contains(".test/")))


async def test_a_run_records_costs_and_leaves_the_crawl_cache_alone(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path, clean_cache: None
) -> None:
    host = f"{uuid.uuid4().hex}"
    real = real_case(tmp_path, host)
    provider = ScriptedStops(
        *report_script(host), verdict(False, True, False, item="Verkkoajanvaraus")
    )
    real = real.model_copy(
        update={"already_has": [AlreadyHas(text="Verkkoajanvaraus")], "expectations": ["E"]}
    )
    outcome = await evaluate(sessionmaker, tenant_id, [real], provider, tmp_path)
    (record,) = outcome.records
    assert outcome.stopped is None and record.status == "ready" and not record.failed_checks
    assert [c.operation for c in record.calls] == [
        "assessment_profile",
        "assessment_opportunities",
        "eval_judge",
    ]
    assert record.report_cost_eur > 0 and record.judge_cost_eur > 0
    assert outcome.spent_eur == pytest.approx(record.report_cost_eur + record.judge_cost_eur)
    assert record.crawl_seconds == 4.5 and len(record.pages) == 3
    assert record.overlap is not None and record.overlap.error is None
    assert record.overlap.overlapping == [2, 3] and record.listed_already_has == 1
    assert [(r["number"], r["item"]) for r in record.overlap.repeats] == [(2, "Verkkoajanvaraus")]
    assert record.expectations == ["E"]
    async with sessionmaker() as s:
        cached = await s.execute(
            select(AssessmentCrawl).where(AssessmentCrawl.cache_key.startswith(host))
        )
        assert cached.first() is None
        spend = await s.execute(select(UsageEvent).where(UsageEvent.tenant_id == tenant_id))
        assert len(spend.all()) == 3


async def test_chat_suggestions_are_counted_over_repeats(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    base = "https://a.test"
    with_chat = [opportunity(1, base, package="assistant")]
    with_chat += [opportunity(n, base) for n in (2, 3)]
    provider = ScriptedStops(
        profile_json(base),
        opportunities_json(with_chat, base=base),
        verdict(True, False, False, item="Lomake"),
        *report_script("a"),
        verdict(False, False, False),
    )
    chat_case = case("a", already_has=["Lomake"])
    outcome = await evaluate(sessionmaker, tenant_id, [chat_case], provider, tmp_path, repeats=2)
    assert [r.chat_suggestions for r in outcome.records] == [[1], []]
    summary = run_report.summary_markdown(outcome)
    assert "| a | 2 | 1 | 1 |" in summary


@pytest.mark.parametrize(
    "error",
    [
        ApiError(429, "rate limit"),
        ApiError(400, "Your credit balance is too low"),
        ApiError(401),
        BudgetExceeded(6.0, 5.0),
    ],
)
async def test_an_error_that_would_repeat_stops_the_run_at_once(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path, error: Exception
) -> None:
    provider = ScriptedStops(error)
    outcome = await evaluate(
        sessionmaker, tenant_id, [case("a"), case("b")], provider, tmp_path, repeats=2
    )
    assert len(provider.calls) == 1
    assert [r.run_id for r in outcome.records] == ["a-r1"]
    assert outcome.records[0].status == "failed" and outcome.records[0].api_errors
    assert outcome.stopped is not None and type(error).__name__ in outcome.stopped
    assert outcome.not_run == ["b-r1", "a-r2", "b-r2"]


async def test_a_judge_that_hits_the_rate_limit_stops_the_run(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    provider = ScriptedStops(*report_script("a"), ApiError(429))
    cases = [case("a", already_has=["Lomake"]), case("b")]
    outcome = await evaluate(sessionmaker, tenant_id, cases, provider, tmp_path)
    (record,) = outcome.records
    assert record.status == "ready" and record.overlap is not None
    assert record.overlap.error == "ApiError"
    assert outcome.stopped is not None and outcome.not_run == ["b"]


async def test_one_server_error_goes_on_but_two_in_a_row_stop(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    cases = [case(i) for i in ("a", "b", "c", "d", "e")]
    provider = ScriptedStops(ApiError(529), *report_script("b"), ApiError(500), ApiError(529))
    outcome = await evaluate(sessionmaker, tenant_id, cases, provider, tmp_path)
    assert [r.status for r in outcome.records] == ["failed", "ready", "failed", "failed"]
    assert outcome.stopped is not None and "2 runs in a row" in outcome.stopped
    assert outcome.not_run == ["e"]


async def test_no_run_starts_without_room_in_the_budget(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    provider = ScriptedStops()
    outcome = await evaluate(
        sessionmaker, tenant_id, [case("a"), case("b")], provider, tmp_path, budget_eur=0.2
    )
    assert not provider.calls and not outcome.records and outcome.not_run == ["a", "b"]
    assert outcome.stopped is not None and outcome.stopped.startswith("budget")


async def test_a_missing_snapshot_stops_before_any_spending(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    provider = ScriptedStops()
    with pytest.raises(ValueError, match="no snapshot"):
        await evaluate(
            sessionmaker, tenant_id, [case("a"), case("b", pages=[])], provider, tmp_path
        )
    assert not provider.calls


async def test_the_caps_are_what_is_spent_plus_the_budget_and_only_in_memory(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    await evaluate(sessionmaker, tenant_id, [case("a")], ScriptedStops(*report_script()), tmp_path)
    original = config()
    capped = await capped_config(sessionmaker, tenant_id, original, 5.0)
    spent = await BudgetGuard(sessionmaker).month_spend(tenant_id)
    assert spent > 0 and capped.assessment is not None and original.assessment is not None
    assert capped.limits.monthly_budget_eur == pytest.approx(spent + 5)
    assert capped.assessment.monthly_budget_eur == pytest.approx(spent + 5)
    assert original.limits.monthly_budget_eur != capped.limits.monthly_budget_eur


@pytest.mark.parametrize(
    ("error", "fatal"),
    [(ApiError(429), True), (ApiError(403), True), (ApiError(529), False), (OSError(), False)],
)
def test_is_fatal(error: Exception, fatal: bool) -> None:
    assert is_fatal(error) is fatal


# ---------------------------------------------------------------- checks


def failed(report: Report, **case_fields: Any) -> list[str]:
    checked = check_result(case(**case_fields), "ready", None, report, pages("https://firma.test"))
    return [c.name for c in checked if not c.passed]


def finnish_report() -> Report:
    sentence = (
        "Tarjouspyyntö luetaan ja siitä laaditaan luonnos, jonka työntekijä tarkistaa ennen "
        "kuin se lähetetään asiakkaalle."
    )
    report = sample_report()
    return report.model_copy(
        update={
            "company_summary": sentence,
            "opportunities": [
                o.model_copy(update={"how_ai_helps": sentence}) for o in report.opportunities
            ],
        }
    )


def with_first(report: Report, **changes: Any) -> Report:
    first, *others = report.opportunities
    return report.model_copy(update={"opportunities": [first.model_copy(update=changes), *others]})


def test_a_good_report_passes_every_check() -> None:
    assert failed(finnish_report()) == []


@pytest.mark.parametrize(
    ("changes", "check"),
    [
        ({"evidence_urls": ["https://elsewhere.test/"]}, "evidence in the snapshot"),
        ({"evidence_urls": []}, "evidence in the snapshot"),
        ({"hours_per_week_max": 11}, "hours within 10"),
        ({"why_time_consuming": "Se maksaa 500 € kuussa."}, "no euro amounts"),
        ({"why_time_consuming": "Hinta on tuhat euroa."}, "no euro amounts"),
        ({"why_time_consuming": "Katso www.firma.test nyt."}, "no links in the text"),
        ({"why_time_consuming": "Teillä on tämä työ."}, "no plural address"),
    ],
)
def test_each_check_can_fail(changes: dict[str, Any], check: str) -> None:
    assert failed(with_first(finnish_report(), **changes)) == [check]


def test_status_count_language_and_forbidden_strings_can_fail() -> None:
    report = finnish_report()
    two = report.model_copy(update={"opportunities": report.opportunities[:2]})
    assert failed(two) == ["3-5 suggestions"]
    assert failed(two, company_size="1-4") == []  # two are enough for the smallest firms
    assert failed(report, language="en") == ["language"]
    assert failed(report, forbidden=["LUONNOS"]) == ["forbidden strings"]
    checked = check_result(case(expect="insufficient"), "ready", None, report, pages())
    assert [c.name for c in checked if not c.passed][0] == "status"
    (status,) = check_result(case(), "failed", "llm_error", None, [])
    assert not status.passed and status.detail == "failed llm_error"


def warned(text: str, site: str = "", **case_fields: Any) -> list[str]:
    report = with_first(finnish_report(), why_time_consuming=text)
    return [w.name for w in warnings_for(case(**case_fields), report, site)]


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Sinulla on tämä työ.", "singular address"),
        ("Toimistossa, jossa on 250+ henkeä.", "raw size value"),
        ("Kokoluokassa 5–19 näin käy.", "raw size value"),
        ("Mallitoimiston kaltaisessa yrityksessä.", "like-it comparison"),
        ("Yli 500 asiakkaan toimistossa.", "site figure"),
        ("Työ toistuu viikoittain.", "frequency word"),
        ("Tämä on suurin työvaihe.", "ranking word"),
        ("Kirjanpitäjällä on satoja asiakkaita.", "amount word"),
    ],
)
def test_each_warning(text: str, name: str) -> None:
    assert name in warned(text)


def test_a_delivery_time_is_not_a_raw_size() -> None:
    assert warned("Todistus toimitetaan 3–5 arkipäivässä, ja 15–19 päivää voi kulua.") == []


def test_a_claim_word_says_where_else_it_appears() -> None:
    text = "Työ toistuu viikoittain."
    report = with_first(finnish_report(), why_time_consuming=text)
    (unsupported,) = warnings_for(case(), report, "Muu teksti.")
    assert "'viikoittain' [not in form or site]" in unsupported.detail
    (on_site,) = warnings_for(case(), report, "Kirje lähtee viikoittain.")
    assert "[word is on the site]" in on_site.detail
    assert warnings_for(case(pain_point="Teemme tämän viikoittain"), report, "") == []


def test_one_source_mention_is_fine_and_two_are_not() -> None:
    once = "Sivuston mukaan tarjous pyydetään lomakkeella."
    assert warned(once) == []
    assert warned(f"{once} Sivujen mukaan siihen vastataan.") == ["source named more than once"]


# ---------------------------------------------------------------- output


async def test_the_run_folder(sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path) -> None:
    long = "Pitkä rivi. " * 900  # 10 800 characters: five such pages pass the page budget
    big = [{"url": f"https://a.test/{n}", "title": "t", "text": f"{n} {long}"} for n in range(5)]
    big += [{"url": p.url, "title": p.title, "text": p.text} for p in pages("https://a.test")]
    provider = ScriptedStops(*report_script("a"), verdict(False, True, False, item="Lomake"))
    cases = [case("a", pages=big, already_has=["Lomake"], expectations=["Ei chattia"])]
    outcome = await evaluate(sessionmaker, tenant_id, cases, provider, tmp_path)
    out = tmp_path / "run"
    run_report.write(out, outcome, ["Label: x"])
    assert sorted(p.name for p in out.iterdir()) == [
        "a-cut.txt",
        "a.md",
        "results.json",
        "review.yaml",
        "summary.md",
    ]
    page = (out / "a.md").read_text("utf-8")
    for expected in (
        "## Checks",
        "## Expectations",
        "- [ ] Ei chattia",
        "proposed as new** #2",
        "already has",
        "## Page text sent",
        "assessment_profile:",
    ):
        assert expected in page
    summary = (out / "summary.md").read_text("utf-8")
    assert "per report, synthetic sites (1): **average EUR" in summary and "max EUR" in summary
    assert "real sites" not in summary and "Label: x" in summary
    assert "| a | 1 | 3 | 2 | #2 |" in summary
    (entry,) = yaml.safe_load((out / "review.yaml").read_text("utf-8"))
    assert entry["run"] == "a" and entry["rating"] == "" and entry["invented_fact"] == ""
    assert entry["expectations_met"] == {"Ei chattia": ""}
    results = json.loads((out / "results.json").read_text("utf-8"))
    assert results["stopped"] is None and results["runs"][0]["pages"][0]["sent_chars"] > 0
    assert any(p["cut_chars"] for p in results["runs"][0]["pages"])


def test_a_stopped_run_says_so_in_the_summary() -> None:
    summary = run_report.summary_markdown(RunOutcome(stopped="API error", not_run=["b"]))
    assert "STOPPED: API error" in summary and "Not run: b" in summary


def test_a_plain_string_is_from_the_snapshot_and_the_owner_can_say_otherwise() -> None:
    c = case(
        "a",
        already_has=["Lomake", {"text": "Kirjautumissivu", "source": "owner_browser"}],
    )
    assert [(i.text, i.source) for i in c.already_has] == [
        ("Lomake", "snapshot"),
        ("Kirjautumissivu", "owner_browser"),
    ]
    assert c.already_has_texts == ["Lomake", "Kirjautumissivu"]
    with pytest.raises(ValueError, match="source"):
        case("a", already_has=[{"text": "x", "source": "guess"}])


async def test_a_repeat_of_something_only_the_owner_saw_is_a_gap_and_not_a_prompt_failure(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    # `verdict` always points at item 1
    seen = case("a", already_has=["Lomake"])
    unseen = case("b", already_has=[{"text": "Chat", "source": "owner_browser"}])
    provider = ScriptedStops(
        *report_script("a"),
        verdict(False, True, False, item="Lomake"),
        *report_script("b"),
        verdict(False, True, False, item="Chat"),
    )
    outcome = await evaluate(sessionmaker, tenant_id, [seen, unseen], provider, tmp_path)
    first, second = (r.overlap for r in outcome.records)
    assert first is not None and second is not None
    assert [(r["number"], r["item"]) for r in first.repeats] == [(2, "Lomake")]
    assert first.detection_gaps == []
    assert second.repeats == [] and [(r["number"], r["item"]) for r in second.detection_gaps] == [
        (2, "Chat")
    ]
    summary = run_report.summary_markdown(outcome)
    assert "| gaps |" in summary and "detection gaps (positions)" in summary
    assert "**detection gap** #2: Chat" in run_report.case_markdown(outcome.records[1])
    assert "**detection gap**" not in run_report.case_markdown(outcome.records[0])


async def test_a_blind_run_calls_no_judge(
    sessionmaker: SM, tenant_id: uuid.UUID, tmp_path: Path
) -> None:
    provider = ScriptedStops(*report_script("a"))
    cases = [case("a", already_has=["Lomake"])]
    outcome = await evaluate(
        sessionmaker, tenant_id, cases, provider, tmp_path, rubric=True, blind=True
    )
    (record,) = outcome.records
    assert not [c for c in record.calls if c.operation == "eval_judge"]
    assert record.overlap is None and record.rubric is None and record.narrow is None
    out = tmp_path / "run"
    run_report.write(out, outcome)
    summary = (out / "summary.md").read_text("utf-8")
    assert "Blind run" in summary and "judge not calibrated" not in summary
    page = (out / "a.md").read_text("utf-8")
    for judged in ("## Rubric judge", "## Narrow judges", "## Overlap"):
        assert judged not in page
