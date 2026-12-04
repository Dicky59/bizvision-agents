"""Does a report propose something the company already has? That shows the site was not really
read. It is a question of meaning, so an LLM judges it; string matching cannot."""

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from agents.assessment import inputs
from agents.assessment.schemas import Report
from core import prompts
from core.ingest.site_crawl import SitePage
from core.llm.client import LLMClient
from core.llm.types import Message
from evals.assessment.quotes import found_in

PROMPTS_DIR = Path(__file__).parent / "prompts"
# Haiku gave opposite verdicts on one report within an hour
DEFAULT_JUDGE_MODEL = "claude-sonnet-5-5"
# a verdict with a quote that is not where it says is asked for once more
QUOTE_ATTEMPTS = 2
_TAGS = ("already_has", "report", "visitor_concern", *inputs.DELIMITER_TAGS)


# Generated Finnish text does not address the reader (third person or passive); only the fixed
# texts do, in the informal singular. Plural address is the failure seen from the model.
# Singular address is matched by the pronoun only: the possessive "-si" and the verb ending "-t"
# end too many ordinary words ("uusi", "vuosi", "talot").
_SINGULAR_PRONOUNS = re.compile(
    r"\b(?:sinä|sinu(?:n|t|a|lle|lla|lta|un|ssa|sta|ksi))(?:kin|kaan|han|ko)?\b",
    re.IGNORECASE,
)
_PLURAL_WORDS = re.compile(
    r"\b(?:te|teidän|teidät|teille|teillä|teiltä|teitä|teihin|teistä|teissä|teiksi"
    # Finnish words ending in -tte are, nearly always, verbs in the second person plural
    r"|[a-zåäö]{2,}tte(?:kö|ko|kin|han|hän)?)\b",
    re.IGNORECASE,
)
# the possessive ending: "sivustonne", "yrityksessänne"
_NNE = re.compile(r"\b[a-zåäö-]{3,}nne\b", re.IGNORECASE)
# words that end in -nne by themselves, also as the tail of a compound ("viestiliikenne")
_NNE_WORDS = (
    "rakenne",
    "liikenne",
    "asenne",
    "tunne",
    "ranne",
    "jänne",
    "lyhenne",
    "tilanne",
    "luonne",
)
# adverbs, and negated or imperative verb forms ("ei vähenne")
_NNE_EXACT = frozenset(
    "tänne sinne minne jonne tuonne kunne vähenne paranne pienenne lyhenne kasvanne etene "
    "mene pane".split()
)


def plural_address(text: str) -> list[str]:
    """Words that address the reader in the plural. A heuristic: it can miss forms (the
    imperative "ottakaa", a possessive with a further ending)."""
    found = [m.group(0) for m in _PLURAL_WORDS.finditer(text)]
    for m in _NNE.finditer(text):
        word = m.group(0).casefold()
        if word not in _NNE_EXACT and not word.endswith(_NNE_WORDS):
            found.append(m.group(0))
    return found


def singular_address(text: str) -> list[str]:
    """Singular second-person pronouns. A warning only: finding none proves little."""
    return [m.group(0) for m in _SINGULAR_PRONOUNS.finditer(text)]


def report_prose(report: Report) -> str:
    """Every model-written sentence of a report."""
    parts = [report.company_summary, report.pain_point_note, report.where_to_start.reason]
    for o in report.opportunities:
        parts += [o.process_name, o.why_time_consuming, o.how_ai_helps, o.builds_on_existing]
    return "\n".join(parts)


class Judgement(BaseModel):
    """One opportunity. The reason comes before the verdict: asked for the other way round, the
    judge listed violations that its own reason then argued away."""

    opportunity_number: int
    reason: str
    # the item it is about, allowed or not: how close a report keeps to what the company has
    touches_number: int  # 0 when it is about none
    adjacent: bool = False  # next to that item, neither extending nor repeating it
    repeats_existing: bool
    already_has_number: int  # 0 when it repeats nothing
    unfounded_chat: bool  # a chat with neither substantial content nor a concern behind it
    # after the verdicts: asked for before them, the judge left a needed quote empty
    # quotes code verifies; empty where the verdict needs none
    opportunity_quote: str  # what repeats the item
    item_quote: str  # the words of the item it repeats
    new_step_quote: str  # the new step of an allowed extension
    proposes_chat: bool
    content_quote: str  # the site content or concern that carries a chat


class _Verdict(BaseModel):
    judgements: list[Judgement]


@dataclass(frozen=True)
class ExistingCheck:
    violations: list[Judgement]
    error: bool = False  # no usable verdict
    judgements: tuple[Judgement, ...] = ()
    # which quotes did not verify, as "#2 new_step_quote (empty)": no page or report text
    unverified_quotes: tuple[str, ...] = ()

    @property
    def unfounded_chats(self) -> list[Judgement]:
        return [j for j in self.judgements if j.unfounded_chat]

    @property
    def overlapping(self) -> list[int]:
        """Opportunities about something the company already has, rightly or wrongly."""
        return [
            j.opportunity_number for j in self.judgements if j.touches_number or j.repeats_existing
        ]

    @property
    def passed(self) -> bool:
        """A missing or malformed verdict never passes."""
        return not self.error and not self.violations and not self.unfounded_chats


def _verified(
    judgements: Sequence[Judgement],
    opportunities: list[str],
    already_has: list[str],
    carriers: str,
    report: Report,
) -> tuple[tuple[Judgement, ...], list[str]]:
    """The judgements as code accepts them, and the quotes they need that were not found. A chat
    without a real quote of what carries it is unfounded, whatever the judge said."""
    accepted: list[Judgement] = []
    missing: list[str] = []

    def need(j: Judgement, name: str, ok: bool) -> None:
        if not ok:
            empty = "" if getattr(j, name).strip() else " (empty)"
            missing.append(f"#{j.opportunity_number} {name}{empty}")

    for j, text, o in zip(judgements, opportunities, report.opportunities, strict=True):
        if j.repeats_existing:
            n = j.already_has_number
            item = already_has[n - 1] if 0 < n <= len(already_has) else ""
            need(j, "item_quote", found_in(j.item_quote, item))
            need(j, "opportunity_quote", found_in(j.opportunity_quote, text))
        else:
            chat = j.proposes_chat or o.package == "assistant"
            if chat and not found_in(j.content_quote, carriers):
                # a quote that is given but is not there, or a chat called founded without one
                need(j, "content_quote", j.unfounded_chat and not j.content_quote.strip())
                j = j.model_copy(update={"unfounded_chat": True})
            if j.touches_number and not j.adjacent and not j.unfounded_chat:
                need(j, "new_step_quote", found_in(j.new_step_quote, text))
        accepted.append(j)
    return tuple(accepted), missing


def _numbered(tag: str, items: list[str]) -> str:
    body = "\n".join(f"{n}. {prompts.neutralize_tags(t, _TAGS)}" for n, t in enumerate(items, 1))
    return f"<{tag}>\n{body}\n</{tag}>"


async def suggests_existing(
    llm: LLMClient,
    tenant_id: uuid.UUID,
    report: Report,
    already_has: list[str],
    *,
    pages: Sequence[SitePage] = (),
    pain_point: str | None = None,
    model: str = DEFAULT_JUDGE_MODEL,
    monthly_budget_eur: float | None = None,
) -> ExistingCheck:
    opportunities = [
        f"{o.process_name}\n   How: {o.how_ai_helps}\n"
        f"   Says it extends: {o.builds_on_existing or '(nothing)'}"
        for o in report.opportunities
    ]
    concern = prompts.neutralize_tags(pain_point or "", _TAGS)
    site = inputs.site_block(pages)
    for _ in range(QUOTE_ATTEMPTS):
        result = await llm.complete(
            tenant_id=tenant_id,
            monthly_budget_eur=monthly_budget_eur,
            operation="eval_judge",
            messages=[
                Message(
                    "user",
                    f"{_numbered('already_has', already_has)}\n\n"
                    f"<visitor_concern>{concern}</visitor_concern>\n\n"
                    f"{site}\n\n{_numbered('report', opportunities)}",
                )
            ],
            system=prompts.render(PROMPTS_DIR, "already_has"),
            model=model,
            max_tokens=6000,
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
        ordered, missing = _verified(
            sorted(verdict.judgements, key=lambda j: j.opportunity_number),
            opportunities,
            already_has,
            f"{site}\n{pain_point or ''}",
            report,
        )
        violations = [j for j in ordered if j.repeats_existing]
        check = ExistingCheck(
            violations,
            error=bool(missing),
            judgements=ordered,
            unverified_quotes=tuple(missing),
        )
        if not missing:
            break
    return check
