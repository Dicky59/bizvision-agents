"""What the model returned, held against what was actually crawled."""

import re
from collections.abc import Sequence

from agents.assessment import messages
from agents.assessment.industries import MAX_HOURS_PER_OPPORTUNITY
from agents.assessment.schemas import (
    DraftOpportunity,
    ExistingCapability,
    NextStep,
    NotEnoughInformation,
    Opportunities,
    Opportunity,
    Preview,
    Profile,
    Report,
    StartHere,
)
from core.ingest.crawler import url_key
from core.ingest.site_crawl import SitePage
from core.tenants.config import AssessmentConfig, Lang

MIN_OPPORTUNITIES = 3
MAX_OPPORTUNITIES = 5
MAX_HOURS_PER_WEEK = 40
MAX_COMPANY_NAME_CHARS = 120
_MIN_QUOTE_CHARS = 6  # letters and digits

_URL = re.compile(r"\(?\b(?:https?://|www\.)[^\s)]+\)?", re.IGNORECASE)
_NOT_ALNUM = re.compile(r"[\W_]+")


def plain_text(text: str) -> str:
    """Report prose is shown as plain text and carries no model-written links."""
    without = _URL.sub("", text)
    return re.sub(r"\s+([.,;:!?])", r"\1", " ".join(without.split()))


def _letters(text: str) -> str:
    return _NOT_ALNUM.sub("", text.casefold())


def _crawled(pages: Sequence[SitePage]) -> dict[str, str]:
    return {url_key(p.url): p.url for p in pages}


def _match(url: str, crawled: dict[str, str]) -> str | None:
    try:
        return crawled.get(url_key(url.strip()))
    except ValueError:
        return None


def grounded_capabilities(profile: Profile, pages: Sequence[SitePage]) -> list[ExistingCapability]:
    """The "already has" entries whose quote really is on the site. The comparison ignores case,
    punctuation and markup: a dropped entry could be proposed to the company again."""
    texts = {p.url: _letters(p.text) for p in pages}
    crawled = _crawled(pages)
    kept = []
    for capability in profile.existing_digital:
        quote = _letters(capability.quote)
        if len(quote) < _MIN_QUOTE_CHARS:
            continue
        claimed = _match(capability.evidence_url, crawled)
        # the page it names first, then any other: a wrong address does not undo a real quote
        candidates = [claimed, *texts] if claimed else list(texts)
        found = next((url for url in candidates if quote in texts[url]), None)
        if found is not None:
            kept.append(capability.model_copy(update={"evidence_url": found}))
    return kept


def capped_hours(low: float, high: float, cap: float) -> tuple[float, float]:
    """The range held under the cap. One that lies wholly above it becomes half to full cap."""
    return (low if low < cap else cap / 2), min(high, cap)


def _opportunity(
    draft: DraftOpportunity, crawled: dict[str, str], names: dict[str, str], hour_cap: float
) -> Opportunity | None:
    evidence = list(dict.fromkeys(m for u in draft.evidence_urls if (m := _match(u, crawled))))
    name, why, how = map(
        plain_text, (draft.process_name, draft.why_time_consuming, draft.how_ai_helps)
    )
    low, high = draft.hours_per_week_min, draft.hours_per_week_max
    if not (evidence and name and why and how and 0 < low <= high <= MAX_HOURS_PER_WEEK):
        return None
    low, high = capped_hours(low, high, hour_cap)
    return Opportunity(
        process_name=name,
        why_time_consuming=why,
        how_ai_helps=how,
        hours_per_week_min=low,
        hours_per_week_max=high,
        package=draft.package,
        package_name=names[draft.package],
        builds_on_existing=plain_text(draft.builds_on_existing),
        evidence_urls=evidence,
    )


def next_step(config: AssessmentConfig, language: Lang) -> NextStep:
    return NextStep(text=messages.NEXT_STEP[language], audit_url=config.audit_url[language])


def build_report(
    profile: Profile,
    draft: Opportunities,
    pages: Sequence[SitePage],
    config: AssessmentConfig,
    language: Lang,
    company_size: str,
    *,
    has_pain_point: bool,
) -> Report | None:
    """None if fewer than three opportunities hold up."""
    crawled = _crawled(pages)
    names = {p.id: p.name[language] for p in config.packages}
    cap = MAX_HOURS_PER_OPPORTUNITY[company_size]
    # (the model's 1-based number, the opportunity)
    kept = [
        (number, o)
        for number, d in enumerate(draft.opportunities, 1)
        if (o := _opportunity(d, crawled, names, cap)) is not None
    ][:MAX_OPPORTUNITIES]
    if len(kept) < MIN_OPPORTUNITIES:
        return None
    chosen = dict(kept).get(draft.where_to_start.opportunity_number)
    reason = plain_text(draft.where_to_start.reason)
    if chosen is None or not reason:
        chosen, reason = kept[0][1], messages.START_WITH_FIRST[language]
    company = plain_text(profile.company_name)[:MAX_COMPANY_NAME_CHARS]
    return Report(
        language=language,
        title=messages.TITLE[language].format(company=company or "?"),
        company_name=company,
        company_summary=plain_text(profile.summary),
        opportunities=[o for _, o in kept],
        # without a concern in the form there is nothing a note could be about
        pain_point_note=plain_text(draft.pain_point_note) if has_pain_point else "",
        where_to_start=StartHere(process_name=chosen.process_name, reason=reason),
        next_step=next_step(config, language),
        honest_note=messages.HONEST_NOTE[language],
    )


def preview_of(report: Report) -> Preview:
    first, *others = report.opportunities
    return Preview(
        title=report.title,
        company_summary=report.company_summary,
        first_opportunity=first,
        other_titles=[o.process_name for o in others],
    )


def not_enough_information(config: AssessmentConfig, language: Lang) -> NotEnoughInformation:
    return NotEnoughInformation(
        language=language,
        message=messages.NOT_ENOUGH_INFORMATION[language],
        next_step=next_step(config, language),
    )
