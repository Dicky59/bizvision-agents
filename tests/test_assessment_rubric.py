"""The rubric judge and its calibration, with a scripted model. All sites invented."""

import json
import uuid
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from evals.assessment import calibration
from evals.assessment.cases import Case
from evals.assessment.rubric import Rubric, judge_report, rates
from tests.assessment_helpers import ScriptedStops, pages
from tests.test_assessment_evals import sample_report

SM = async_sessionmaker[AsyncSession]


def a_case() -> Case:
    return Case.model_validate(
        {
            "id": "a",
            "url": "https://a.test",
            "industry": "construction",
            "company_size": "5-19",
            "pages": [{"url": p.url, "title": p.title, "text": p.text} for p in pages()],
        }
    )


def rubric_json(rating: str = "good", *sentences: str) -> str:
    return json.dumps(
        {
            "claims": [
                {"field": "#1 why", "sentence": s, "why": "x", "mark": "invented_fact"}
                for s in sentences
            ],
            "weaknesses": [],
            "reasoning": "One two three four five six seven eight.",
            "rating": rating,
        }
    )


@pytest.mark.parametrize(
    ("reply", "usable"), [(rubric_json(), True), ('{"rating": "fine"}', False)]
)
async def test_judge_report_needs_a_complete_verdict(
    sessionmaker: SM, tenant_id: uuid.UUID, reply: str, usable: bool
) -> None:
    provider = ScriptedStops(reply, reply, reply)
    llm = LLMClient(provider, sessionmaker, BudgetGuard(sessionmaker), 0.92)
    case = a_case()
    got = await judge_report(llm, tenant_id, case, sample_report(), case.site_pages(), [])
    assert (got is not None) == usable


def test_rates_give_both_numbers() -> None:
    assert rates(["good", "acceptable", "acceptable", "bad"]) == (
        "good 1/4 (25 %), good or acceptable 3/4 (75 %)"
    )
    assert rates([]) == "no rated reports"


def test_review_reads_marks_and_the_not_counted_note(tmp_path: Path) -> None:
    path = tmp_path / "review.yaml"
    path.write_text(
        "- {run: a, rating: good, invented_fact: no, notes: ''}\n"
        "- {run: b, rating: acceptable, invented_fact: 'yes', notes: 'NOT COUNTED (old)'}\n"
        "- {run: c, rating: good, invented_fact: '', notes: ''}\n",
        encoding="utf-8",
    )
    got = calibration.load_review(path)
    assert [(r.invented_fact, r.counted) for r in got.values()] == [
        (False, True),
        (True, False),
        (None, True),
    ]


def test_comparison_lists_disagreements_and_missed_sentences() -> None:
    item = calibration.Item("a", a_case(), sample_report())
    owner = calibration.Review("good", False, "owner note", True)
    judged = Rubric.model_validate_json(rubric_json("acceptable", "Mail is sorted by hand."))
    assert calibration.caught("Mail is sorted by hand", judged)
    assert not calibration.caught("Something else entirely.", judged)
    text = calibration.markdown(
        calibration.Results([(item, owner, judged)], [("k", "Missed one.", False)])
    )
    assert "same rating 0/1" in text
    assert "invented_fact: owner **no**, judge **yes**" in text
    assert "unsupported_claim: owner" not in text  # not marked by the owner: not compared
    assert not calibration.caught("Mail is sorted by hand", judged, "unsupported_claim")
    assert "**MISSED**: k: Missed one." in text


def test_a_changed_snapshot_is_refused() -> None:
    item = calibration.Item("a", a_case(), sample_report(), [("https://a.test/", 1)])
    with pytest.raises(ValueError, match="no snapshot"):
        calibration.site_of(item, [Path(".")])


async def test_findings_the_judge_found_support_for_are_dropped(
    sessionmaker: SM, tenant_id: uuid.UUID
) -> None:
    data = json.loads(rubric_json("good", "Kept.", "Dropped."))
    data["claims"][1]["mark"] = "supported"
    llm = LLMClient(ScriptedStops(json.dumps(data)), sessionmaker, BudgetGuard(sessionmaker), 0.92)
    case = a_case()
    got = await judge_report(llm, tenant_id, case, sample_report(), case.site_pages(), [])
    assert got is not None
    assert [i.sentence for i in got.invented_facts] == ["Kept."]
