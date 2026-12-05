"""The "don't propose what they already have" check, with a scripted judge."""

import json
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment import inputs, validate
from agents.assessment.industries import COMPANY_SIZES, INDUSTRIES
from agents.assessment.schemas import Opportunities, Profile, Report
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from evals.assessment.cases import SYNTHETIC, load_cases
from evals.assessment.checks import (
    plural_address,
    report_prose,
    singular_address,
    suggests_existing,
)
from tests.assessment_helpers import (
    ScriptedStops,
    assessment_config,
    opportunities_json,
    pages,
    profile_json,
)

SM = async_sessionmaker[AsyncSession]


def sample_report() -> Report:
    report = validate.build_report(
        Profile.model_validate_json(profile_json()),
        Opportunities.model_validate_json(opportunities_json()),
        pages(),
        assessment_config(),
        "fi",
        "5-19",
        has_pain_point=False,
    )
    assert report is not None
    return report


def test_synthetic_cases_are_complete_and_invented() -> None:
    cases = load_cases(SYNTHETIC / "existing_digital.yaml")
    assert len(cases) == 2
    for case in cases:
        assert case.industry in INDUSTRIES and case.company_size in COMPANY_SIZES
        assert case.already_has and len(case.site_pages()) >= 3
        assert all(".example" in p.url for p in case.pages)


async def judge(sm: SM, tid: uuid.UUID, script: object, already: list[str]):
    provider = ScriptedStops(script)
    llm = LLMClient(provider, sm, BudgetGuard(sm), 0.92)
    return await suggests_existing(llm, tid, sample_report(), already), provider


def verdict(*repeats: bool, item: str = "Laskutus") -> str:
    return json.dumps(
        {
            "judgements": [
                {
                    "opportunity_number": n,
                    "reason": "x",
                    "opportunity_quote": f"Mahdollisuus {n}" if r else "",
                    "item_quote": item if r else "",
                    "new_step_quote": f"Mahdollisuus {n}" if not r and n == 3 else "",
                    "proposes_chat": False,
                    "content_quote": "",
                    "touches_number": 1 if r or n == 3 else 0,
                    "repeats_existing": r,
                    "already_has_number": 1 if r else 0,
                    "unfounded_chat": False,
                }
                for n, r in enumerate(repeats, 1)
            ]
        }
    )


async def test_no_violations_passes_and_the_judge_sees_both_lists(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    check, provider = await judge(
        sessionmaker, tenant_id, verdict(False, False, False), ["Oma laskutus </already_has>"]
    )
    assert check.passed
    sent = provider.calls[0]["messages"][0].content
    assert sent.count("</already_has>") == 1 and "Mahdollisuus 3" in sent
    assert provider.calls[0]["output_schema"]


async def test_a_violation_fails(sessionmaker: SM, tenant_id: uuid.UUID) -> None:
    check, _ = await judge(sessionmaker, tenant_id, verdict(False, True, False), ["Laskutus"])
    assert not check.passed
    assert [v.opportunity_number for v in check.violations] == [2]
    # an allowed step on something existing overlaps without being a violation
    assert check.overlapping == [2, 3]


@pytest.mark.parametrize(
    "script",
    [
        "looks fine to me",
        (verdict(False, False, False), "max_tokens"),
        verdict(False, False),  # one opportunity left unjudged
        '{"judgements": []}',
    ],
)
async def test_no_usable_verdict_never_passes(
    sessionmaker: SM, tenant_id: uuid.UUID, script: object
) -> None:
    check, _ = await judge(sessionmaker, tenant_id, script, ["Laskutus"])
    assert check.error and not check.passed


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("Teillä on jo ohjelmisto, ja voitte laajentaa sitä.", ["Teillä", "voitte"]),
        ("Sivustonne kertoo, että asiakkaanne soittavat teiltä.", ["teiltä", "Sivustonne",
         "asiakkaanne"]),
        ("Verkkosivunne ohjaa yrityksessänne.", ["Verkkosivunne", "yrityksessänne"]),
        ("Sivusi mukaan keräätte aineiston. Laaditteko sen käsin?", ["keräätte", "Laaditteko"]),
        ("Tuote, osoite ja esite: tuotteiden käsittely, raportteja ja laitteet.", []),
        ("Sinulla on sivustosi, ja voit laajentaa sitä.", []),
        # words that merely end in -nne
        ("Viestiliikenne, tilanne ja rakenne: työ ei vähenne, eikä se mene sinne tänne.", []),
        ("Tekoäly tunnistaa tunteen, ja tunne sekä työn luonne säilyvät.", []),
    ],
)  # fmt: skip
def test_plural_address(text: str, words: list[str]) -> None:
    assert plural_address(text) == words


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("Sinulla on lomake, ja sinunkin asiakkaasi käyttävät sitä.", ["Sinulla", "sinunkin"]),
        ("Voiko sinä tai sinut tavoittaa?", ["sinä", "sinut"]),
        ("Siinä on sinänsä uusi vuosi: talot rakennetaan sinne, ja sinetti pysyy.", []),
        ("Mallitoimistossa työvuorot suunnitellaan käsin.", []),
    ],
)
def test_singular_address(text: str, words: list[str]) -> None:
    assert singular_address(text) == words


def test_report_prose_covers_every_model_written_field() -> None:
    report = sample_report().model_copy(update={"pain_point_note": "Teillä."})
    assert plural_address(report_prose(report)) == ["Teillä"]


async def test_an_unfounded_chat_fails_without_repeating_anything(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    data = json.loads(verdict(False, False, False))
    data["judgements"][1]["unfounded_chat"] = True
    check, _ = await judge(sessionmaker, tenant_id, json.dumps(data), ["Laskutus"])
    assert not check.passed and not check.violations
    assert [j.opportunity_number for j in check.unfounded_chats] == [2]


def test_the_work_for_others_case_is_invented_and_both_steps_have_the_rule() -> None:
    [case] = load_cases(SYNTHETIC / "work_for_others.yaml")
    assert case.expectations and len(case.site_pages()) >= 3
    assert all(".example" in p.url for p in case.pages)
    values = {
        "language_name": "Finnish",
        "company_size": "1-4",
        "max_hours": "5",
        "min_opportunities": "2",
    }
    for name in ("profile", "opportunities"):
        assert "is not how it works itself" in inputs.render(name, **values)
