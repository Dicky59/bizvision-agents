"""What the model returned, held against what was actually crawled."""

import re
from collections.abc import Collection, Sequence

from agents.assessment import messages
from agents.assessment.industries import MAX_HOURS_PER_OPPORTUNITY
from agents.assessment.names import NO_NAMES, PersonNames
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
MIN_OPPORTUNITIES_SMALLEST = 2  # for 1-4 people a third one tended to be padding
MAX_OPPORTUNITIES = 5
MAX_HOURS_PER_WEEK = 40
MAX_COMPANY_NAME_CHARS = 120
_MIN_QUOTE_CHARS = 6  # letters and digits

EUROS = re.compile(r"€|\beur(?:o|oa|on|oja|ojen|os)?\b", re.IGNORECASE)
# a link with a scheme or "www.", or an address with a path ("firma.fi/asiantuntijat/x")
_URL = re.compile(
    r"\(?\b(?:https?://|www\.|(?:[a-z0-9-]+\.)+[a-z]{2,24}/)[^\s)]*\)?", re.IGNORECASE
)
# before a capital only, so that "n. 500 euroa" stays one sentence
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-ZÅÄÖ])")
_AMOUNT = re.compile(
    r"\d(?:[\d .,–-]*\d)?\s*(?:€|eur(?:o|oa|on|oja|ojen|os)?\b)|€\s*\d(?:[\d .,]*\d)?",
    re.IGNORECASE,
)
_NOT_ALNUM = re.compile(r"[\W_]+")


def min_opportunities(company_size: str) -> int:
    return MIN_OPPORTUNITIES_SMALLEST if company_size == "1-4" else MIN_OPPORTUNITIES


def _banned(text: str, names: PersonNames) -> bool:
    """Text a report must not carry: a money amount, or a person named on the site."""
    return bool(EUROS.search(text)) or names.found_in(text)


def _dirty(o: DraftOpportunity, names: PersonNames) -> bool:
    text = (o.process_name, o.why_time_consuming, o.how_ai_helps, o.builds_on_existing)
    return any(_banned(t, names) for t in text)


def needs_cleaning(draft: Opportunities, names: PersonNames = NO_NAMES) -> bool:
    """Whether the model's own text names money (also a price copied from the site) or a person."""
    closing = (draft.pain_point_note, draft.where_to_start.reason)
    return any(_dirty(o, names) for o in draft.opportunities) or any(
        _banned(t, names) for t in closing
    )


def _clean_sentences(text: str, names: PersonNames) -> str:
    return " ".join(s for s in _SENTENCE_END.split(text) if not _banned(s, names))


def _clean_name(heading: str, names: PersonNames) -> str:
    """A heading is not made of sentences, so only the amount or the person's name goes."""
    if EUROS.search(heading):
        heading = EUROS.sub("", _AMOUNT.sub("", heading))
    if names.found_in(heading):
        heading = names.removed_from(heading)
    return " ".join(heading.split()).strip(" ,:;-–()")


def emptied_by_cleaning(draft: Opportunities, names: PersonNames = NO_NAMES) -> set[int]:
    """1-based numbers of the suggestions in which cleaning leaves a required text empty.
    `build_report` drops these first, as long as the minimum holds."""

    def emptied(o: DraftOpportunity) -> bool:
        texts = (o.why_time_consuming, o.how_ai_helps)
        return (_banned(o.process_name, names) and not _clean_name(o.process_name, names)) or any(
            _banned(t, names) and not _clean_sentences(t, names) for t in texts
        )

    return {number for number, o in enumerate(draft.opportunities, 1) if emptied(o)}


def cleaned(draft: Opportunities, language: Lang, names: PersonNames = NO_NAMES) -> Opportunities:
    """The draft without the sentences that state an amount or name a person. A required text that
    had no other sentence gets a fixed one, so that every suggestion is still usable."""

    def clean(o: DraftOpportunity) -> DraftOpportunity:
        if not _dirty(o, names):
            return o
        title, why, how = o.process_name, o.why_time_consuming, o.how_ai_helps
        if _banned(title, names):
            title = _clean_name(title, names) or messages.UNNAMED_OPPORTUNITY[language]
        if _banned(why, names):
            why = _clean_sentences(why, names) or messages.WHY_REMOVED[language]
        if _banned(how, names):
            how = _clean_sentences(how, names) or messages.HOW_REMOVED[language]
        return o.model_copy(
            update={
                "process_name": title,
                "why_time_consuming": why,
                "how_ai_helps": how,
                "builds_on_existing": _clean_sentences(o.builds_on_existing, names),
            }
        )

    start = draft.where_to_start
    return draft.model_copy(
        update={
            "opportunities": [clean(o) for o in draft.opportunities],
            "where_to_start": start.model_copy(
                update={"reason": _clean_sentences(start.reason, names)}
            ),
            "pain_point_note": _clean_sentences(draft.pain_point_note, names),
        }
    )


def repeats_email_agent(draft: Opportunities) -> bool:
    return sum(o.package == "email_agent" for o in draft.opportunities) > 1


def proposes_assistant(draft: Opportunities) -> bool:
    return any(o.package == "assistant" for o in draft.opportunities)


def _one_email_agent(
    kept: list[tuple[int, Opportunity]], preferred: int, expendable: Collection[int]
) -> list[tuple[int, Opportunity]]:
    """One email agent per report: the one the model says to start with, else the first. An
    expendable one stays only if there is no other."""
    emails = [number for number, o in kept if o.package == "email_agent"]
    if len(emails) < 2:
        return kept
    candidates = [n for n in emails if n not in expendable] or emails
    stays = preferred if preferred in candidates else candidates[0]
    return [(n, o) for n, o in kept if o.package != "email_agent" or n == stays]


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
    minimum: int | None = None,
    expendable: Collection[int] = (),
    has_chat: bool = False,
    names: PersonNames = NO_NAMES,
) -> Report | None:
    """None if too few opportunities hold up (`minimum`, by default `min_opportunities`).
    A second `email_agent` suggestion is dropped, and so are the `expendable` ones (the model's
    numbers), the last first, while more than the minimum remain. With `has_chat` (the visitor
    said so) every `assistant` suggestion goes: extending a chat belongs in the audit."""
    crawled = _crawled(pages)
    package_names = {p.id: p.name[language] for p in config.packages}
    cap = MAX_HOURS_PER_OPPORTUNITY[company_size]
    # (the model's 1-based number, the opportunity)
    valid = [
        (number, o)
        for number, d in enumerate(draft.opportunities, 1)
        if not (has_chat and d.package == "assistant")
        and (o := _opportunity(d, crawled, package_names, cap)) is not None
    ]
    start = draft.where_to_start.opportunity_number
    required = minimum or min_opportunities(company_size)
    kept = _one_email_agent(valid, start, expendable)
    for number, o in reversed(list(kept)):
        if number in expendable and len(kept) > required:
            kept.remove((number, o))
    kept = kept[:MAX_OPPORTUNITIES]
    if len(kept) < required:
        return None
    chosen = dict(kept).get(draft.where_to_start.opportunity_number)
    reason = plain_text(draft.where_to_start.reason)
    if chosen is None or not reason:
        chosen, reason = kept[0][1], messages.START_WITH_FIRST[language]
    company = plain_text(profile.company_name)[:MAX_COMPANY_NAME_CHARS]
    # the summary comes from the profile step, so it is cleaned here: no retry would change it
    summary = plain_text(profile.summary)
    if names.found_in(summary):
        summary = _clean_sentences(summary, names) or company
    return Report(
        language=language,
        title=messages.TITLE[language].format(company=company or "?"),
        company_name=company,
        company_summary=summary,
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
