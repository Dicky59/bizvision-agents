"""The quote checks of the narrow judges and of the existing-capability check. All invented."""

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment.schemas import Report
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from evals.assessment import calibration
from evals.assessment.cases import Case
from evals.assessment.checks import suggests_existing
from evals.assessment.narrow import Narrow, judge_narrow, markdown_lines
from evals.assessment.report_checks import check_result
from tests.assessment_helpers import ScriptedStops
from tests.test_assessment_evals import sample_report, verdict
from tests.test_assessment_rubric import a_case

SM = async_sessionmaker[AsyncSession]
NOTICE = "Special category data under GDPR: it needs a lawful basis and safeguards."


class ByJudge(ScriptedStops):
    """Answers by the schema asked for, so a retry gets the same judge's reply. A list of
    replies is used in order."""

    def __init__(self, replies: dict[str, str | list[str]]) -> None:
        super().__init__()
        self.replies = replies

    def _next(self, kind: str, **kw: Any) -> str:
        self.calls.append({"kind": kind, **kw})
        reply = self.replies[kw["output_schema"]["title"]]
        return reply.pop(0) if isinstance(reply, list) else reply


async def run(
    sm: SM,
    tid: uuid.UUID,
    *,
    report: Report | None = None,
    case: Case | None = None,
    claims: list[dict[str, Any]] | None = None,
    health: list[dict[str, Any]] | None = None,
    pairs: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
) -> Narrow:
    report = report or sample_report()
    entries = [
        {
            "opportunity": n,
            "data_worked_on": "x",
            "processes_health_data": False,
            "kept_out_quote": "",
            "notice_quote": "",
        }
        for n in range(1, len(report.opportunities) + 1)
    ]
    for given in health or []:
        entries[given["opportunity"] - 1] |= given
    provider = ByJudge(
        {
            "_Claims": json.dumps({"claims": claims or []}),
            "_HealthList": json.dumps({"opportunities": entries}),
            "_Contradictions": json.dumps({"pairs": pairs or []}),
            "_Errors": json.dumps({"errors": errors or []}),
        }
    )
    llm = LLMClient(provider, sm, BudgetGuard(sm), 0.92)
    case = case or a_case()
    return await judge_narrow(llm, tid, case, report, case.site_pages(), [])


def claim(report_quote: str, source_quote: str, supported: bool) -> dict[str, Any]:
    return {
        "field": "summary",
        "report_quote": report_quote,
        "why": "x",
        "states_fact": True,
        "source_quote": source_quote,
        "supported": supported,
    }


async def test_a_claim_is_cleared_only_by_a_source_quote_that_exists(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    report = sample_report().model_copy(update={"company_summary": "They use a ledger tool."})
    page = a_case().site_pages()[0].text[:40]
    for source, supported, found in [
        (page, True, 0),
        (f"{page[:12]} ... {page[-12:]}", True, 0),
        (f"{page[:12]} ... not on any page", True, 1),
        (page, False, 1),
        ("words that no page has", True, 1),
        ("", True, 1),
    ]:
        got = await run(
            sessionmaker,
            tenant_id,
            report=report,
            claims=[claim("They use a ledger tool.", source, supported)],
        )
        assert len(got.of("invented_fact")) == found, (source, supported)
    got = await run(
        sessionmaker, tenant_id, report=report, claims=[claim("Not in the report.", "", False)]
    )
    assert not got.findings and len(got.unverified) == 1


async def test_what_states_nothing_about_the_company_is_not_listed(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    report = sample_report().model_copy(update={"company_summary": "If they use a tool."})
    got = await run(
        sessionmaker,
        tenant_id,
        report=report,
        claims=[claim("If they use a tool.", "", False) | {"states_fact": False}],
    )
    assert not got.findings and not got.unverified


@pytest.mark.parametrize(
    ("industry", "package", "entry", "how", "found"),
    [
        ("construction", "custom", {"processes_health_data": True}, "", 1),
        ("construction", "reporting", {"processes_health_data": True}, "", 1),
        ("construction", "email_agent", {}, "", 0),
        # enforced by code in healthcare, whatever the judge says
        ("health", "email_agent", {}, "", 1),
        ("health", "assistant", {"kept_out_quote": "No patient data."}, "No patient data.", 1),
        ("health", "assistant", {"notice_quote": NOTICE}, NOTICE, 0),
        ("health", "custom", {}, "", 0),
        ("health", "custom", {"processes_health_data": True, "notice_quote": NOTICE}, "", 1),
        (
            "health",
            "custom",
            {"processes_health_data": True, "kept_out_quote": "No patient data."},
            "No patient data.",
            0,
        ),
    ],
)
async def test_health_data_notice(
    sessionmaker: SM,
    tenant_id: uuid.UUID,
    industry: str,
    package: str,
    entry: dict[str, Any],
    how: str,
    found: int,
) -> None:
    report = sample_report()
    first = report.opportunities[0]
    first.package = package  # type: ignore[assignment]
    first.how_ai_helps = f"Does a thing. {how}"
    for other in report.opportunities[1:]:
        other.package = "custom"
    case = a_case().model_copy(update={"industry": industry})
    got = await run(
        sessionmaker,
        tenant_id,
        report=report,
        case=case,
        health=[{"opportunity": 1, **entry}],
    )
    assert len(got.of("health_data")) == found


async def test_contradictions_and_errors_need_real_quotes(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    report = sample_report()
    how = report.opportunities[0].how_ai_helps
    pair = {
        "section": "where to start",
        "section_quote": report.where_to_start.reason,
        "opportunity": 1,
        "opportunity_quote": how,
        "why": "x",
        "contradicts": True,
    }
    error = {"field": "#1 how", "sentence": how, "wrong": how.split()[0], "correct": "Other"}
    got = await run(
        sessionmaker,
        tenant_id,
        report=report,
        pairs=[
            pair,
            {**pair, "section_quote": "never written"},
            {**pair, "contradicts": False},
        ],
        errors=[error, {**error, "wrong": "absent"}, {**error, "correct": error["wrong"]}],
    )
    assert [f.judge for f in got.findings] == ["consistency", "proofreading"]
    assert [f.judge for f in got.unverified] == ["consistency", "proofreading"]


async def test_a_judge_without_a_verdict_is_named(sessionmaker: SM, tenant_id: uuid.UUID) -> None:
    llm = LLMClient(ScriptedStops(*["no"] * 12), sessionmaker, BudgetGuard(sessionmaker), 0.92)
    case = a_case()
    got = await judge_narrow(llm, tenant_id, case, sample_report(), case.site_pages(), [])
    assert got.failed == ["invented_fact", "health_data", "consistency", "proofreading"]


@pytest.mark.parametrize(
    ("change", "usable"),
    [
        ({}, True),
        ({"opportunity_quote": "not there"}, False),
        ({"item_quote": "not there"}, False),
        ({"already_has_number": 9}, False),
    ],
)
async def test_a_violation_needs_its_quotes(
    sessionmaker: SM, tenant_id: uuid.UUID, change: dict[str, Any], usable: bool
) -> None:
    data = json.loads(verdict(False, True, False))
    data["judgements"][1] |= change
    llm = LLMClient(
        ScriptedStops(*[json.dumps(data)] * 2), sessionmaker, BudgetGuard(sessionmaker), 0.92
    )
    check = await suggests_existing(llm, tenant_id, sample_report(), ["Laskutus"])
    assert check.error != usable and not check.passed
    assert bool(check.unverified_quotes) != usable


@pytest.mark.parametrize(
    ("quote", "unfounded"), [("repeated questions", False), ("a large FAQ", True), ("", True)]
)
async def test_a_chat_is_founded_only_by_a_real_quote(
    sessionmaker: SM, tenant_id: uuid.UUID, quote: str, unfounded: bool
) -> None:
    data = json.loads(verdict(False, False, False))
    data["judgements"][0] |= {"proposes_chat": True, "content_quote": quote}
    llm = LLMClient(
        ScriptedStops(*[json.dumps(data)] * 2), sessionmaker, BudgetGuard(sessionmaker), 0.92
    )
    check = await suggests_existing(
        llm, tenant_id, sample_report(), ["Laskutus"], pain_point="Answering repeated questions"
    )
    assert bool(check.unfounded_chats) == unfounded


@pytest.mark.parametrize(("second", "usable"), [("good", True), ("bad", False)])
async def test_a_quote_that_does_not_verify_is_asked_for_once_more(
    sessionmaker: SM, tenant_id: uuid.UUID, second: str, usable: bool
) -> None:
    report = sample_report().model_copy(update={"company_summary": "They use a ledger tool."})
    good = json.dumps({"claims": [claim("They use a ledger tool.", "", False)]})
    bad = json.dumps({"claims": [claim("Not in the report.", "", False)]})
    entries = [
        {
            "opportunity": n,
            "data_worked_on": "x",
            "processes_health_data": False,
            "kept_out_quote": "",
            "notice_quote": "",
        }
        for n in range(1, len(report.opportunities) + 1)
    ]
    provider = ByJudge(
        {
            "_Claims": [bad, good if second == "good" else bad],
            "_HealthList": json.dumps({"opportunities": entries}),
            "_Contradictions": '{"pairs": []}',
            "_Errors": '{"errors": []}',
        }
    )
    llm = LLMClient(provider, sessionmaker, BudgetGuard(sessionmaker), 0.92)
    case = a_case()
    got = await judge_narrow(llm, tenant_id, case, report, case.site_pages(), [])
    assert (got.failed == []) == usable
    assert len(provider.calls) == 5
    assert len(got.of("invented_fact")) == int(usable) and len(got.unverified) == int(not usable)


async def test_the_existing_check_retries_a_bad_quote(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    good = verdict(False, True, False)
    data = json.loads(good)
    data["judgements"][1]["item_quote"] = "not there"
    provider = ScriptedStops(json.dumps(data), good)
    llm = LLMClient(provider, sessionmaker, BudgetGuard(sessionmaker), 0.92)
    check = await suggests_existing(llm, tenant_id, sample_report(), ["Laskutus"])
    assert not check.error and len(provider.calls) == 2


def test_no_judge_runs_while_a_holdout_report_is_unrated(tmp_path: Path) -> None:
    runs = [
        {"run_id": "tuned", "holdout": False, "result": {"kind": "report"}},
        {"run_id": "held", "holdout": True, "result": {"kind": "report"}},
        {"run_id": "empty", "holdout": True, "result": {"kind": "insufficient"}},
    ]
    (tmp_path / "results.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")

    def unrated(rating: str, invented: bool | None) -> list[str]:
        reviews = {"held": calibration.Review(rating, invented, "", True)}
        return calibration.unrated_holdout(tmp_path, reviews)

    assert calibration.unrated_holdout(tmp_path, {}) == ["held"]
    assert unrated("", False) == ["held"] and unrated("good", None) == ["held"]
    assert unrated("good", False) == []


@pytest.mark.parametrize(
    ("held_good", "invented", "verdict"),
    [(4, False, "**met**"), (3, False, "NOT met"), (5, True, "NOT met")],
)
def test_the_gate_is_the_owners_marks(held_good: int, invented: bool, verdict: str) -> None:
    real = a_case().model_copy(update={"pages": []})
    rows = []
    for n in range(16):
        held = n < 5
        case = real.model_copy(update={"holdout": held})
        good = n < held_good if held else False  # the other sites do not decide
        item = calibration.Item(f"s{n}", case, sample_report())
        review = calibration.Review("good" if good else "acceptable", invented and n == 0, "", True)
        rows.append((item, review))
    assert verdict in "\n".join(calibration.gate_lines(rows))
    assert "not evaluated" in "\n".join(calibration.gate_lines(rows[5:]))


async def test_invented_fact_can_be_switched_off(sessionmaker: SM, tenant_id: uuid.UUID) -> None:
    report = sample_report()
    entries = [
        {
            "opportunity": n,
            "data_worked_on": "x",
            "processes_health_data": False,
            "kept_out_quote": "",
            "notice_quote": "",
        }
        for n in range(1, len(report.opportunities) + 1)
    ]
    provider = ByJudge(
        {
            "_HealthList": json.dumps({"opportunities": entries}),
            "_Contradictions": '{"pairs": []}',
            "_Errors": '{"errors": []}',
        }
    )
    llm = LLMClient(provider, sessionmaker, BudgetGuard(sessionmaker), 0.92)
    case = a_case()
    got = await judge_narrow(
        llm, tenant_id, case, report, case.site_pages(), [], invented_fact=False
    )
    assert len(provider.calls) == 3 and got.skipped == ["invented_fact"] and not got.failed
    assert "- not run: invented_fact" in markdown_lines(got)


def test_without_the_rubric_the_gate_and_narrow_lists_remain() -> None:
    item = calibration.Item("a", a_case(), sample_report())
    owner = calibration.Review("good", False, "", True)
    results = calibration.Results([(item, owner, None)], rubric=False)
    results.checked["a"] = Narrow(skipped=["invented_fact"])
    text = calibration.markdown(results)
    assert "## Gate" in text and "not run: invented_fact" in text
    assert "Rubric judge: not run." in text and "Disagreements" not in text


@pytest.mark.parametrize(("chats", "passed"), [(0, True), (1, True), (2, False)])
def test_one_assistant_at_most_and_nothing_is_deleted(chats: int, passed: bool) -> None:
    report = sample_report()
    for n, o in enumerate(report.opportunities):
        o.package = "assistant" if n < chats else "custom"
    case = a_case()
    checks = check_result(case, "ready", None, report, case.site_pages())
    (check,) = [c for c in checks if c.name == "one assistant at most"]
    assert check.passed == passed and len(report.opportunities) == 3
