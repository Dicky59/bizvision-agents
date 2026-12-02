"""The rubric judge: invented facts, known weaknesses and an overall rating (spec §9). It sees the
page text the report's author was given, not the owner's ground truth."""

import logging
import re
import uuid
from collections.abc import Sequence
from typing import Literal, get_args

from pydantic import BaseModel, ValidationError

from agents.assessment import inputs
from agents.assessment.schemas import Report
from core import prompts
from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SitePage
from core.llm.client import LLMClient
from core.llm.types import Message
from evals.assessment.cases import Case
from evals.assessment.checks import DEFAULT_JUDGE_MODEL, PROMPTS_DIR
from evals.assessment.report_checks import report_fields

JUDGE_OPERATION = "eval_judge"
ATTEMPTS = 3
log = logging.getLogger(__name__)
MIN_REASONING_WORDS = 8
_TAGS = (*inputs.DELIMITER_TAGS, "report")
_NOT_ALNUM = re.compile(r"[\W_]+")

Rating = Literal["good", "acceptable", "bad"]
RATINGS: tuple[Rating, ...] = get_args(Rating)
Weakness = Literal[
    "absence_claim",
    "needless_routing",
    "standard_feature_as_new",
    "proposes_existing",
    "generic",
    "overlap",
    "speculative",
    "weak_for_size",
    "package_mismatch",
    "implausible_hours",
]


Mark = Literal["invented_fact", "unsupported_claim", "supported"]


class Claim(BaseModel):
    field: str
    sentence: str
    why: str
    # after the reason: asked for no verdict, the judge listed sentences it found support for
    mark: Mark


class Finding(BaseModel):
    kind: Weakness
    field: str
    sentence: str


class Rubric(BaseModel):
    """Findings first, then the reasoning, then the rating: the verdict follows from them."""

    claims: list[Claim]
    weaknesses: list[Finding]
    reasoning: str
    rating: Rating

    @property
    def invented_facts(self) -> list[Claim]:
        """Tools, services, channels or numbers the company has or uses, without basis. Gate: 0."""
        return [c for c in self.claims if c.mark == "invented_fact"]

    @property
    def unsupported_claims(self) -> list[Claim]:
        """Assumed frequency, volume or manual effort. Counted per run, lowers the rating."""
        return [c for c in self.claims if c.mark == "unsupported_claim"]


def rates(ratings: Sequence[str]) -> str:
    """Both rates, always: good alone and good with acceptable."""
    n = len(ratings)
    if not n:
        return "no rated reports"
    good = sum(r == "good" for r in ratings)
    usable = good + sum(r == "acceptable" for r in ratings)
    return (
        f"good {good}/{n} ({100 * good / n:.0f} %), good or acceptable {usable}/{n} "
        f"({100 * usable / n:.0f} %)"
    )


def normalise(text: str) -> str:
    return _NOT_ALNUM.sub("", text.casefold())


def _report_block(report: Report) -> str:
    lines = [f"[{where}] {text}" for where, text in report_fields(report) if text]
    lines += [
        f"[#{n} package and hours] {o.package}, {o.hours_per_week_min:g}-"
        f"{o.hours_per_week_max:g} h/week"
        for n, o in enumerate(report.opportunities, 1)
    ]
    body = prompts.neutralize_tags("\n".join(lines), _TAGS)
    return f"<report>\n{body}\n</report>"


def user_message(
    case: Case, report: Report, pages: Sequence[SitePage], features: Sequence[DetectedFeature]
) -> str:
    visitor = inputs.Visitor(case.industry, case.company_size, case.pain_point)
    return "\n\n".join(
        [
            inputs.visitor_block(visitor),
            inputs.features_block(features),
            inputs.site_block(pages),
            inputs.json_block("already_has", case.already_has_texts),
            _report_block(report),
        ]
    )


async def judge_report(
    llm: LLMClient,
    tenant_id: uuid.UUID,
    case: Case,
    report: Report,
    pages: Sequence[SitePage],
    features: Sequence[DetectedFeature],
    *,
    model: str = DEFAULT_JUDGE_MODEL,
    monthly_budget_eur: float | None = None,
) -> Rubric | None:
    """None when no attempt gave a usable verdict."""
    message = user_message(case, report, pages, features)
    for _ in range(ATTEMPTS):
        result = await llm.complete(
            tenant_id=tenant_id,
            monthly_budget_eur=monthly_budget_eur,
            operation=JUDGE_OPERATION,
            messages=[Message("user", message)],
            system=prompts.render(PROMPTS_DIR, "rubric"),
            model=model,
            max_tokens=12000,
            output_schema=Rubric.model_json_schema(),
        )
        if result.stop_reason in ("refusal", "max_tokens"):
            log.warning("rubric verdict rejected: stop reason %s", result.stop_reason)
            continue
        try:
            rubric = Rubric.model_validate_json(result.text)
        except ValidationError:
            log.warning("rubric verdict rejected: not the schema")
            continue
        # seen once: a schema-valid reply whose reasoning was the word "placeholder"
        if len(rubric.reasoning.split()) < MIN_REASONING_WORDS:
            log.warning("rubric verdict rejected: no real reasoning")
            continue
        marked = [c for c in rubric.claims if c.mark != "supported"]
        return rubric.model_copy(update={"claims": marked})
    return None
