"""Building the model-facing blocks. Page text, titles, addresses, form fields and the profile
(which is derived from the pages) are all untrusted (rule 5)."""

import html
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from agents.assessment.industries import INDUSTRIES, VISITOR_HAS
from core import prompts
from core.ingest.features import DetectedFeature, describe
from core.ingest.site_crawl import SitePage
from core.tenants.config import Lang, PackageConfig

PROMPTS_DIR = Path(__file__).parent / "prompts"
DELIMITER_TAGS = (
    "site",
    "page",
    "visitor",
    "profile",
    "already_has",
    "detected_features",
    "packages",
    "package",
)
MAX_SITE_CHARS = 40_000  # page text per call (ADR-013)
# letters and digits; shorter lines (headings, labels, prices) are kept even if repeated
MIN_REPEAT_CHARS = 20
_NOT_ALNUM = re.compile(r"[\W_]+")
LANGUAGE_NAMES: dict[Lang, str] = {"fi": "Finnish", "en": "English"}


@dataclass(frozen=True)
class Visitor:
    """What was typed into the form."""

    industry: str
    company_size: str
    pain_point: str | None
    has: tuple[str, ...] = ()  # ids of VISITOR_HAS ticked in the form


def render(name: str, **values: str) -> str:
    return prompts.render(PROMPTS_DIR, name, **values)


def _defuse(text: str) -> str:
    return prompts.neutralize_tags(text, DELIMITER_TAGS)


def _attribute(text: str) -> str:
    return html.escape(text, quote=True)


def allot(lengths: Sequence[int], total: int) -> list[int]:
    """Share `total` characters between pages: short ones stay whole, and what they leave over
    is split between the longer ones."""
    shares = [0] * len(lengths)
    left = total
    order = sorted(range(len(lengths)), key=lambda i: lengths[i])
    for done, i in enumerate(order):
        shares[i] = min(lengths[i], left // (len(order) - done))
        left -= shares[i]
    return shares


def drop_repeats(pages: Sequence[SitePage]) -> list[str]:
    """Each page's text without the lines an earlier page already has (testimonials, contact
    blocks and teasers that a site puts on many pages). The first copy stays."""
    seen: set[str] = set()
    texts = []
    for page in pages:
        kept: list[str] = []
        own: set[str] = set()
        for line in page.text.split("\n"):
            key = _NOT_ALNUM.sub("", line.casefold())
            if len(key) >= MIN_REPEAT_CHARS:
                if key in seen:
                    continue
                own.add(key)
            kept.append(line)
        seen |= own  # a line repeated within one page is that page's own business
        texts.append(re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip())
    return texts


@dataclass(frozen=True)
class PageShare:
    """What the model gets of one page."""

    url: str
    sent: str
    cut: str  # left out for lack of room
    repeated_chars: int  # left out because an earlier page has it


def page_shares(pages: Sequence[SitePage], total: int = MAX_SITE_CHARS) -> list[PageShare]:
    texts = drop_repeats(pages)
    shares = allot([len(t) for t in texts], total)
    return [
        PageShare(page.url, text[:share], text[share:], max(0, len(page.text) - len(text)))
        for page, text, share in zip(pages, texts, shares, strict=True)
    ]


def site_block(pages: Sequence[SitePage], total: int = MAX_SITE_CHARS) -> str:
    parts = [
        f'<page url="{_attribute(page.url)}" title="{_attribute(page.title)}">\n'
        f"{_defuse(share.sent)}\n</page>"
        for page, share in zip(pages, page_shares(pages, total), strict=True)
    ]
    return "<site>\n" + "\n".join(parts) + "\n</site>"


def json_block(tag: str, value: object) -> str:
    return f"<{tag}>\n{_defuse(json.dumps(value, ensure_ascii=False, indent=1))}\n</{tag}>"


def features_block(features: Sequence[DetectedFeature]) -> str:
    """What code found in the raw HTML. Fixed values and crawled addresses only. Weaker signals
    (a possible chat, an unrecognised script) are not passed on: what the model should make of
    them is a prompt decision that has not been taken."""
    return json_block(
        "detected_features",
        [
            {k: v for k, v in asdict(f).items() if v is not None and k != "certainty"}
            for f in features
            if f.certainty == "detected"
        ],
    )


_POSSIBLE_CHAT = "possible chat widget from an unrecognised provider"
# links: they join the "already has" list as entries of unknown use
_LINKS: dict[str, str] = {
    "tool": "A linked app of another provider",
    "booking": "A link to, or an embedded frame of, online booking in another system",
}
LINK_KIND = "link to another provider"


def possible_signals_block(features: Sequence[DetectedFeature]) -> str | None:
    """Weaker findings for the report step: facts about the HTML, never about what the company
    has or uses. None when there are none, so that most prompts stay as they are."""
    signals = [
        {"what": _POSSIBLE_CHAT, "host": f.vendor, "page": f.page_url}
        for f in features
        if f.certainty == "possible" and f.kind == "chat"
    ]
    return json_block("possible_signals", signals) if signals else None


def linked_capabilities(features: Sequence[DetectedFeature]) -> list[dict[str, object]]:
    """Links to other providers' apps and booking pages, in the same list as the rest: kept
    apart, a report once ignored them. What the company does with them stays unknown."""
    return [
        {
            "what": f"{_LINKS[f.kind]} ({f.vendor}); what it does for the company is not known",
            "kind": LINK_KIND,
            "used_by": "unclear",
            "functions": [],
            "page": f.page_url,
        }
        for f in features
        if f.certainty == "possible" and f.kind in _LINKS
    ]


def numbered_capabilities(items: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    return [{"number": n, **item} for n, item in enumerate(items, 1)]


def detected_capabilities(features: Sequence[DetectedFeature]) -> list[dict[str, object]]:
    """The same as entries of the "already has" list, added by code: the second step must not
    depend on the first model having copied them."""
    return [
        # on the company's own site, so for its own customers' contact with it
        {"what": text, "kind": "detected on the website", "used_by": "company", "page": f.page_url}
        for f in features
        if (text := describe(f)) is not None
    ]


STATED_KIND = "stated by the visitor"


def stated_capabilities(has: Sequence[str]) -> list[dict[str, object]]:
    """What the visitor ticked, as entries of the "already has" list, in the list's own order.
    An unticked box says nothing."""
    return [
        {"what": what, "kind": STATED_KIND, "used_by": "company"}
        for key, what in VISITOR_HAS.items()
        if key in has
    ]


def visitor_block(visitor: Visitor) -> str:
    return json_block(
        "visitor",
        {
            "industry": INDUSTRIES[visitor.industry]["en"],
            "company_size_employees": visitor.company_size,
            "visitor_concern": visitor.pain_point or "",
        },
    )


def packages_block(packages: Sequence[PackageConfig], language: Lang) -> str:
    return json_block(
        "packages",
        [
            {"id": p.id, "name": p.name[language], "what_it_is": p.summary[language]}
            for p in packages
        ],
    )
