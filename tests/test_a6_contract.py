"""docs/a6-api-contract.md and its fixtures match the API, and hold no eval case."""

import json
import re
from pathlib import Path

import pytest
import yaml

from agents.assessment.industries import COMPANY_SIZES, VISITOR_HAS
from api.routers.assessment import AssessmentView, Created
from core.assessments.form import INDUSTRIES

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "a6-api-contract.md"
FIXTURES = ROOT / "docs" / "a6-contract" / "fixtures"
LOCAL_CASES = ROOT / "evals" / "assessment" / "local"
VIEWS = sorted(p for p in FIXTURES.glob("*.json") if p.stem not in ("created", "errors"))


def _load(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", VIEWS, ids=lambda p: p.stem)
def test_each_view_fixture_is_exactly_what_the_api_returns(path: Path) -> None:
    data = _load(path)
    assert AssessmentView.model_validate(data).model_dump(mode="json") == data


def test_the_fixtures_cover_every_state() -> None:
    statuses = {AssessmentView.model_validate(_load(p)).status for p in VIEWS}
    assert statuses == {
        "pending",
        "crawling",
        "analysing",
        "writing",
        "ready",
        "insufficient",
        "failed",
    }
    codes = {AssessmentView.model_validate(_load(p)).error_code for p in VIEWS} - {None}
    assert codes == {"unreachable", "blocked", "robots_disallowed", "internal"}


def test_created_and_errors_fixtures() -> None:
    created = _load(FIXTURES / "created.json")
    assert Created.model_validate(created).model_dump(mode="json") == created
    errors = _load(FIXTURES / "errors.json")
    assert isinstance(errors, dict)
    for name, e in errors.items():
        assert e["body"]["error"]["code"] == name
        assert set(e["body"]["error"]) <= {"code", "fields"}
        assert (e["status"] == 429) == ("Retry-After" in e.get("headers", {}))


def test_the_contract_lists_the_form_values_the_api_accepts() -> None:
    doc = DOC.read_text(encoding="utf-8")
    for industry, labels in INDUSTRIES.items():
        assert f"| `{industry}` | {labels['fi']} | {labels['en']} |" in doc
    for size in COMPANY_SIZES:
        assert f"`{size}`" in doc
    for item in VISITOR_HAS:
        assert f"| `{item}` |" in doc


def test_the_contract_quotes_the_checkbox_texts_exactly() -> None:
    doc = " ".join(DOC.read_text(encoding="utf-8").split())
    assert (
        "**Lähetä raportti sähköpostiini. BizVision voi olla minuun yhteydessä raportin "
        "tiimoilta.**" in doc
    )
    assert "**Send the report to my email. BizVision may contact me about the report.**" in doc
    assert "**Saa lähettää yhden muistutusviestin**" in doc


def _eval_names() -> set[str]:
    """Distinctive labels of every local eval case's domain (the list is gitignored)."""
    names: set[str] = set()
    for path in LOCAL_CASES.glob("cases*.yaml"):
        text = path.read_text(encoding="utf-8")
        for url in re.findall(r"https?://[^\s'\"]+", text):
            host = re.sub(r"^https?://(www\.)?", "", url).split("/")[0].lower()
            label = host.split(".")[0]
            if len(label) >= 5:
                names.add(label)
        data = yaml.safe_load(text)
        cases = data.get("cases", data) if isinstance(data, dict) else data
        for case in cases if isinstance(cases, list) else []:
            if isinstance(case, dict) and isinstance(case.get("name"), str):
                if len(case["name"]) >= 5:
                    names.add(case["name"].lower())
    return names - {"bizvision"}  # our own site is a case too, and the contract names it


def test_no_eval_case_appears_in_the_contract_or_its_fixtures() -> None:
    names = _eval_names()
    if not names:
        pytest.skip("no local eval case list (it is gitignored)")
    texts = [DOC.read_text(encoding="utf-8")]
    texts += [p.read_text(encoding="utf-8") for p in FIXTURES.glob("*.json")]
    found = {n for n in names for t in texts if n in t.lower()}
    assert not found, "eval case names in public docs: " + ", ".join(sorted(found))
