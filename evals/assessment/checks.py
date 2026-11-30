"""Does a report propose something the company already has? That shows the site was not really
read. It is a question of meaning, so an LLM judges it; string matching cannot."""

import uuid
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from agents.assessment.schemas import Report
from core import prompts
from core.llm.client import LLMClient
from core.llm.types import Message

PROMPTS_DIR = Path(__file__).parent / "prompts"
DEFAULT_JUDGE_MODEL = "claude-haiku-5-5"
_TAGS = ("already_has", "report")


class Judgement(BaseModel):
    """One opportunity. The reason comes before the verdict: asked for the other way round, the
    judge listed violations that its own reason then argued away."""

    opportunity_number: int
    reason: str
    repeats_existing: bool
    already_has_number: int  # 0 when it repeats nothing


class _Verdict(BaseModel):
    judgements: list[Judgement]


@dataclass(frozen=True)
class ExistingCheck:
    violations: list[Judgement]
    error: bool = False  # no usable verdict

    @property
    def passed(self) -> bool:
        """A missing or malformed verdict never passes."""
        return not self.error and not self.violations


def _numbered(tag: str, items: list[str]) -> str:
    body = "\n".join(f"{n}. {prompts.neutralize_tags(t, _TAGS)}" for n, t in enumerate(items, 1))
    return f"<{tag}>\n{body}\n</{tag}>"


async def suggests_existing(
    llm: LLMClient,
    tenant_id: uuid.UUID,
    report: Report,
    already_has: list[str],
    *,
    model: str = DEFAULT_JUDGE_MODEL,
    monthly_budget_eur: float | None = None,
) -> ExistingCheck:
    opportunities = [
        f"{o.process_name}\n   How: {o.how_ai_helps}\n"
        f"   Says it extends: {o.builds_on_existing or '(nothing)'}"
        for o in report.opportunities
    ]
    result = await llm.complete(
        tenant_id=tenant_id,
        monthly_budget_eur=monthly_budget_eur,
        operation="eval_judge",
        messages=[
            Message(
                "user",
                f"{_numbered('already_has', already_has)}\n\n{_numbered('report', opportunities)}",
            )
        ],
        system=prompts.render(PROMPTS_DIR, "already_has"),
        model=model,
        max_tokens=2000,
        output_schema=_Verdict.model_json_schema(),
    )
    if result.stop_reason in ("refusal", "max_tokens"):
        return ExistingCheck([], error=True)
    try:
        verdict = _Verdict.model_validate_json(result.text)
    except ValidationError:
        return ExistingCheck([], error=True)
    judged = sorted(j.opportunity_number for j in verdict.judgements)
    if judged != list(range(1, len(opportunities) + 1)):
        return ExistingCheck([], error=True)  # an opportunity left unjudged has not passed
    return ExistingCheck([j for j in verdict.judgements if j.repeats_existing])
