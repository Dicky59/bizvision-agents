"""Narrow judges: one question each, answered with quotes that code verifies. Their findings are
listed for the owner to confirm; none of them passes or fails a run (ADR-013).

A quote is required to clear a claim or a suggestion, so a made-up one clears nothing. A finding
whose own quote is not in the report is kept apart as unverified. What no judge lists, no check
here can see."""

import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Literal

from pydantic import BaseModel, ValidationError

from agents.assessment import inputs
from agents.assessment.schemas import Report
from core import prompts
from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SitePage
from core.llm.client import LLMClient
from core.llm.types import Message
from evals.assessment.cases import Case
from evals.assessment.checks import DEFAULT_JUDGE_MODEL, PROMPTS_DIR, QUOTE_ATTEMPTS
from evals.assessment.quotes import found_in
from evals.assessment.report_checks import report_fields

JUDGE_OPERATION = "eval_judge"
ATTEMPTS = 3
# in healthcare these receive health data whether or not they are meant to (owner's rule)
HEALTH_PACKAGES = ("assistant", "email_agent")
_TAGS = (*inputs.DELIMITER_TAGS, "report")
log = logging.getLogger(__name__)
_ELLIPSIS = re.compile(r"\.\.\.|…")

JudgeName = Literal["invented_fact", "health_data", "consistency", "proofreading"]
# lists to read, whose recall (invented_fact) or precision (proofreading) is not established
ADVISORY: tuple[JudgeName, ...] = ("invented_fact", "proofreading")


class Finding(BaseModel):
    judge: JudgeName
    where: str
    quote: str
    why: str


class Narrow(BaseModel):
    findings: list[Finding] = []
    unverified: list[Finding] = []  # the judge's quote is not where it says
    failed: list[JudgeName] = []  # no usable verdict: not the same as nothing found
    skipped: list[JudgeName] = []  # switched off: nor is this

    def of(self, judge: JudgeName) -> list[Finding]:
        return [f for f in self.findings if f.judge == judge]

    def add(self, finding: Finding, *, verified: bool) -> None:
        (self.findings if verified else self.unverified).append(finding)


class _Claim(BaseModel):
    field: str
    report_quote: str
    why: str
    # asked for outright: the judge listed conditionals and proposals while its own reason said
    # they state nothing about the company
    states_fact: bool
    source_quote: str
    supported: bool


class _Claims(BaseModel):
    claims: list[_Claim]


class _Health(BaseModel):
    opportunity: int
    data_worked_on: str
    processes_health_data: bool
    kept_out_quote: str
    notice_quote: str


class _HealthList(BaseModel):
    opportunities: list[_Health]


class _Contradiction(BaseModel):
    section: Literal["where to start", "pain point note"]
    section_quote: str
    opportunity: int
    opportunity_quote: str
    why: str
    contradicts: bool


class _Contradictions(BaseModel):
    pairs: list[_Contradiction]


class _Error(BaseModel):
    field: str
    sentence: str
    wrong: str
    correct: str


class _Errors(BaseModel):
    errors: list[_Error]


async def _ask[T: BaseModel](
    llm: LLMClient,
    tenant_id: uuid.UUID,
    prompt: str,
    message: str,
    schema: type[T],
    *,
    model: str,
    monthly_budget_eur: float | None,
    complete: Callable[[T], bool] = lambda verdict: True,
) -> T | None:
    for _ in range(ATTEMPTS):
        result = await llm.complete(
            tenant_id=tenant_id,
            monthly_budget_eur=monthly_budget_eur,
            operation=JUDGE_OPERATION,
            messages=[Message("user", message)],
            system=prompts.render(PROMPTS_DIR, prompt),
            model=model,
            max_tokens=8000,
            output_schema=schema.model_json_schema(),
        )
        if result.stop_reason not in ("refusal", "max_tokens"):
            try:
                verdict = schema.model_validate_json(result.text)
            except ValidationError:
                pass
            else:
                if complete(verdict):
                    return verdict
        log.warning("%s verdict rejected", prompt)
    return None


def report_block(report: Report) -> str:
    lines = [f"[{where}] {text}" for where, text in report_fields(report) if text]
    lines += [f"[#{n} package] {o.package}" for n, o in enumerate(report.opportunities, 1)]
    body = prompts.neutralize_tags("\n".join(lines), _TAGS)
    return f"<report>\n{body}\n</report>"


def _sources(case: Case, pages: Sequence[SitePage], features: Sequence[DetectedFeature]) -> str:
    """What the report's author was given. `already_has` is left out: the author did not see all
    of it."""
    visitor = inputs.Visitor(case.industry, case.company_size, case.pain_point)
    return "\n\n".join(
        [inputs.visitor_block(visitor), inputs.features_block(features), inputs.site_block(pages)]
    )


def _add_claims(out: Narrow, report: Report, sources: str, verdict: _Claims) -> bool:
    """Each `_add_*` returns whether every quote the judge gave is where it says."""
    verified = True
    fields = dict(report_fields(report))
    whole = "\n".join(fields.values())
    for c in verdict.claims:
        if not c.states_fact:
            continue
        # a quote may skip text with an ellipsis: then every part must be there
        parts = [p for p in _ELLIPSIS.split(c.source_quote) if p.strip()]
        in_source = bool(parts) and all(found_in(p, sources) for p in parts)
        if c.supported and in_source:
            continue
        why = c.why
        if c.supported:
            verified = False
            why = f"the source quoted for it is not in the sources: '{c.source_quote}'. {why}"
        found = found_in(c.report_quote, fields.get(c.field) or whole)
        verified &= found
        out.add(
            Finding(judge="invented_fact", where=c.field, quote=c.report_quote, why=why),
            verified=found,
        )
    return verified


def _add_health(out: Narrow, case: Case, report: Report, verdict: _HealthList) -> bool:
    verified = True
    for entry, o in zip(verdict.opportunities, report.opportunities, strict=True):
        for quote in (entry.kept_out_quote, entry.notice_quote):
            if quote.strip() and not found_in(quote, o.how_ai_helps):
                verified = False
        enforced = case.industry == "health" and o.package in HEALTH_PACKAGES
        if not enforced:
            if not entry.processes_health_data:
                continue
            if found_in(entry.kept_out_quote, o.how_ai_helps):
                continue
        notice = entry.notice_quote
        if "gdpr" in notice.casefold() and found_in(notice, o.how_ai_helps):
            continue
        why = (
            "in healthcare this package receives health data: the notice is required"
            if enforced
            else f"processes special-category data ({entry.data_worked_on}) with no GDPR notice"
        )
        out.add(
            Finding(
                judge="health_data",
                where=f"#{entry.opportunity}",
                quote=o.process_name,
                why=why,
            ),
            verified=True,
        )
    return verified


def _add_contradictions(out: Narrow, report: Report, verdict: _Contradictions) -> bool:
    verified = True
    sections = {
        "where to start": report.where_to_start.reason,
        "pain point note": report.pain_point_note,
    }
    for p in verdict.pairs:
        if not p.contradicts:
            continue
        n = p.opportunity
        o = report.opportunities[n - 1] if 0 < n <= len(report.opportunities) else None
        text = f"{o.process_name}\n{o.why_time_consuming}\n{o.how_ai_helps}" if o else ""
        found = found_in(p.section_quote, sections[p.section]) and found_in(
            p.opportunity_quote, text
        )
        verified &= found
        out.add(
            Finding(
                judge="consistency",
                where=f"{p.section} / #{n}",
                quote=p.section_quote,
                why=f"against '{p.opportunity_quote}': {p.why}",
            ),
            verified=found,
        )
    return verified


def _add_errors(out: Narrow, report: Report, verdict: _Errors) -> bool:
    verified = True
    prose = "\n".join(text for _, text in report_fields(report))
    for e in verdict.errors:
        if e.wrong.strip() == e.correct.strip():
            continue
        # case matters in a correction, so the wrong form is matched as written
        found = found_in(e.sentence, prose) and e.wrong in e.sentence and e.wrong in prose
        verified &= found
        out.add(
            Finding(
                judge="proofreading",
                where=e.field,
                quote=e.sentence,
                why=f"'{e.wrong}' should be '{e.correct}'",
            ),
            verified=found,
        )
    return verified


async def _judged[T: BaseModel](
    out: Narrow,
    name: JudgeName,
    ask: Callable[[], Awaitable[T | None]],
    add: Callable[[Narrow, T], bool],
) -> None:
    """One judge into `out`. If the retry's quotes do not verify either, its findings are still
    listed but the judge is named as having no usable verdict."""
    result, verified = Narrow(), False
    for attempt in range(1, QUOTE_ATTEMPTS + 1):
        verdict = await ask()
        if verdict is None:
            break
        result = Narrow()
        verified = add(result, verdict)
        if verified:
            break
        log.warning("%s: a quote did not verify (attempt %d)", name, attempt)
    out.findings += result.findings
    out.unverified += result.unverified
    if not verified:
        out.failed.append(name)


async def judge_narrow(
    llm: LLMClient,
    tenant_id: uuid.UUID,
    case: Case,
    report: Report,
    pages: Sequence[SitePage],
    features: Sequence[DetectedFeature],
    *,
    model: str = DEFAULT_JUDGE_MODEL,
    monthly_budget_eur: float | None = None,
    invented_fact: bool = True,
) -> Narrow:
    out = Narrow() if invented_fact else Narrow(skipped=["invented_fact"])
    block = report_block(report)
    sources = _sources(case, pages, features)

    numbers = list(range(1, len(report.opportunities) + 1))
    industry = inputs.visitor_block(inputs.Visitor(case.industry, case.company_size, None))

    def ask[T: BaseModel](
        prompt: str,
        message: str,
        schema: type[T],
        complete: Callable[[T], bool] = lambda verdict: True,
    ) -> Callable[[], Awaitable[T | None]]:
        return lambda: _ask(
            llm,
            tenant_id,
            prompt,
            message,
            schema,
            model=model,
            monthly_budget_eur=monthly_budget_eur,
            complete=complete,
        )

    if invented_fact:
        await _judged(
            out,
            "invented_fact",
            ask("invented_fact", f"{sources}\n\n{block}", _Claims),
            lambda o, v: _add_claims(o, report, sources, v),
        )
    await _judged(
        out,
        "health_data",
        ask(
            "health_data",
            f"{industry}\n\n{block}",
            _HealthList,
            lambda v: [e.opportunity for e in v.opportunities] == numbers,
        ),
        lambda o, v: _add_health(o, case, report, v),
    )
    await _judged(
        out,
        "consistency",
        ask("consistency", block, _Contradictions),
        lambda o, v: _add_contradictions(o, report, v),
    )
    await _judged(
        out,
        "proofreading",
        ask("proofreading", block, _Errors),
        lambda o, v: _add_errors(o, report, v),
    )
    return out


def markdown_lines(result: Narrow) -> list[str]:
    def label(name: JudgeName) -> str:
        return f"{name} (advisory)" if name in ADVISORY else name

    lines = [f"- {label(f.judge)} {f.where}: {f.quote} ({f.why})" for f in result.findings]
    lines += [
        f"- unverified {label(f.judge)} {f.where} (quote not found): {f.quote} ({f.why})"
        for f in result.unverified
    ]
    lines += [f"- NO USABLE VERDICT: {label(name)}" for name in result.failed]
    lines = lines or ["- nothing found"]
    return lines + [f"- not run: {name}" for name in result.skipped]
