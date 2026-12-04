"""What code can say about one eval result. Checks pass or fail. Warnings are text matches that
can be wrong: they point a reader at sentences, and whether a claim is invented is left to the
judges and the owner."""

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from agents.assessment.industries import MAX_HOURS_PER_OPPORTUNITY
from agents.assessment.schemas import NotEnoughInformation, Report
from agents.assessment.validate import EUROS, min_opportunities
from core.ingest.language import detect_language
from core.ingest.site_crawl import SitePage
from evals.assessment.cases import Case
from evals.assessment.checks import plural_address, report_prose, singular_address

_LINKS = re.compile(r"https?://|\bwww\.", re.IGNORECASE)
# the form's size choices written as they are; "3–5 arkipäivää" is not one of them
_RAW_SIZE = re.compile(r"250\s?\+|(?<![\d.,])(?:1[-–]4|5[-–]19|20[-–]49|50[-–]249)(?!\d)")
_LIKE_IT = re.compile(r"kaltai\w+|\b(?:firm|company|business|practice) like\b", re.IGNORECASE)
_SOURCE = re.compile(
    r"\b(?:sivu(?:ston|jen|n) mukaan|(?:sivustolla|sivuilla) (?:kerrotaan|mainitaan|sanotaan)"
    r"|(?:toimisto|yritys) (?:itse )?kertoo|oman kuvauksen mukaan"
    r"|according to (?:the|its) (?:web)?site|the (?:web)?site (?:says|states))",
    re.IGNORECASE,
)
_CLAIMS = {
    "frequency": re.compile(
        r"\b(?:päivittäi\w*|viikoittai\w*|kuukausittai\w*|vuosittai\w*|jatkuvasti|toistuvasti"
        r"|usein|joka (?:päivä|viikko|kuukausi|vuosi)\w*|daily|weekly|monthly|yearly|often"
        r"|constantly|every (?:day|week|month|year))\b",
        re.IGNORECASE,
    ),
    "ranking": re.compile(
        r"\b(?:suurin(?: osa)?|suurimm\w+|suurimp\w+|eniten|tärkein\w*|valtaosa\w*"
        r"|pääasialli\w+|biggest|largest|the most|main)\b",
        re.IGNORECASE,
    ),
    "amount": re.compile(
        r"\b(?:paljon|runsaasti|satoja|satojen|kymmeni[äe]\w*|tuhansi\w+|merkittäv\w+ osa\w*"
        r"|suur\w+ määr\w+|a lot of|many|hundreds|thousands|dozens)\b",
        re.IGNORECASE,
    ),
}
# a count the site gives about the company, used where the report argues about the work
_SITE_FIGURE = re.compile(
    r"\d[\d  ]*\+?\s*(?:aktiivis\w+\s+)?(?:asiak\w+|toimeksian\w+|taloyhti\w+|asiantunti\w+"
    r"|työntekij\w+|henki?\w*|erikois\w+|toimipist\w+|huoneist\w+|clients|customers|cases"
    r"|employees|staff)",
    re.IGNORECASE,
)
_SENTENCES = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class Warn:
    name: str
    detail: str


def report_fields(report: Report) -> Iterator[tuple[str, str]]:
    """(where, text) of every model-written field."""
    yield "summary", report.company_summary
    for n, o in enumerate(report.opportunities, 1):
        yield f"#{n} name", o.process_name
        yield f"#{n} why", o.why_time_consuming
        yield f"#{n} how", o.how_ai_helps
        yield f"#{n} builds on", o.builds_on_existing
    yield "pain point note", report.pain_point_note
    yield "where to start", report.where_to_start.reason


def check_result(
    case: Case,
    status: str,
    error_code: str | None,
    result: Report | NotEnoughInformation | None,
    pages: Sequence[SitePage],
) -> list[Check]:
    checks = [Check("status", status == case.expect, f"{status} {error_code or ''}".strip())]
    if result is not None:
        text = json.dumps(result.model_dump(mode="json"), ensure_ascii=False).casefold()
        found = [s for s in case.forbidden if s.casefold() in text]
        checks.append(Check("forbidden strings", not found, ", ".join(found)))
    if not isinstance(result, Report):
        return checks
    count = len(result.opportunities)
    fewest = min_opportunities(case.company_size)
    checks.append(Check(f"{fewest}-5 suggestions", fewest <= count <= 5, str(count)))
    # one product per site; reported only: nothing deletes a suggestion
    for package, name in (("assistant", "assistant"), ("email_agent", "email agent")):
        found = [n for n, o in enumerate(result.opportunities, 1) if o.package == package]
        listed = ", ".join(f"#{n}" for n in found)
        checks.append(Check(f"one {name} at most", len(found) <= 1, listed))
    crawled = {p.url for p in pages}
    stray = [u for o in result.opportunities for u in o.evidence_urls if u not in crawled]
    no_evidence = [n for n, o in enumerate(result.opportunities, 1) if not o.evidence_urls]
    checks.append(
        Check("evidence in the snapshot", not stray and not no_evidence, f"{stray}{no_evidence}")
    )
    cap = MAX_HOURS_PER_OPPORTUNITY[case.company_size]
    over = [
        f"#{n} {o.hours_per_week_min:g}-{o.hours_per_week_max:g}"
        for n, o in enumerate(result.opportunities, 1)
        if not 0 < o.hours_per_week_min <= o.hours_per_week_max <= cap
    ]
    checks.append(Check(f"hours within {cap:g}", not over, ", ".join(over)))
    prose = report_prose(result)
    for name, pattern in (("no euro amounts", EUROS), ("no links in the text", _LINKS)):
        hits = [m.group(0) for m in pattern.finditer(prose)]
        checks.append(Check(name, not hits, ", ".join(hits)))
    spoken = detect_language(prose)
    checks.append(
        Check(
            "language",
            result.language == case.language and spoken == case.language,
            f"report {result.language}, text {spoken}",
        )
    )
    if case.language == "fi":
        plural = plural_address(prose)
        checks.append(Check("no plural address", not plural, ", ".join(plural)))
    return checks


def _claim_basis(word: str, concern: str, site_text: str) -> str:
    """Where the word itself also appears. That the site has the word does not show that it says
    it about the same work."""
    if word in concern:
        return "in the form"
    return "word is on the site" if word in site_text else "not in form or site"


def warnings_for(case: Case, report: Report, site_text: str) -> list[Warn]:
    """`site_text`: the page text the model was sent."""
    found: list[Warn] = []
    prose = report_prose(report)
    if singular := singular_address(prose):
        found.append(Warn("singular address", ", ".join(singular)))
    concern, site = (case.pain_point or "").casefold(), site_text.casefold()
    sources: list[str] = []
    for where, text in report_fields(report):
        for name, pattern in (("raw size value", _RAW_SIZE), ("like-it comparison", _LIKE_IT)):
            found += [Warn(name, f"{where}: {m.group(0)}") for m in pattern.finditer(text)]
        sources += [f"{where}: {m.group(0)}" for m in _SOURCE.finditer(text)]
        if where.endswith(("why", "how", "where to start", "note")):
            found += [
                Warn("site figure", f"{where}: {m.group(0).strip()}")
                for m in _SITE_FIGURE.finditer(text)
            ]
        for sentence in _SENTENCES.split(text):
            for kind, pattern in _CLAIMS.items():
                for m in pattern.finditer(sentence):
                    basis = _claim_basis(m.group(0).casefold(), concern, site)
                    if basis != "in the form":
                        found.append(
                            Warn(f"{kind} word", f"{where} '{m.group(0)}' [{basis}]: {sentence}")
                        )
    if len(sources) > 1:
        found.append(Warn("source named more than once", "; ".join(sources)))
    return found
