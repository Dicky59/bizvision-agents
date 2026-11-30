"""Building the model-facing blocks. Page text, titles, addresses, form fields and the profile
(which is derived from the pages) are all untrusted (rule 5)."""

import html
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from agents.assessment.industries import INDUSTRIES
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
MAX_SITE_CHARS = 24_000  # page text per call, for the cost target
LANGUAGE_NAMES: dict[Lang, str] = {"fi": "Finnish", "en": "English"}


@dataclass(frozen=True)
class Visitor:
    """What was typed into the form."""

    industry: str
    company_size: str
    pain_point: str | None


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


def site_block(pages: Sequence[SitePage], total: int = MAX_SITE_CHARS) -> str:
    parts = [
        f'<page url="{_attribute(page.url)}" title="{_attribute(page.title)}">\n'
        f"{_defuse(page.text[:share])}\n</page>"
        for page, share in zip(pages, allot([len(p.text) for p in pages], total), strict=True)
    ]
    return "<site>\n" + "\n".join(parts) + "\n</site>"


def json_block(tag: str, value: object) -> str:
    return f"<{tag}>\n{_defuse(json.dumps(value, ensure_ascii=False, indent=1))}\n</{tag}>"


def features_block(features: Sequence[DetectedFeature]) -> str:
    """What code found in the raw HTML. Fixed values and crawled addresses only."""
    return json_block(
        "detected_features",
        [{k: v for k, v in asdict(f).items() if v is not None} for f in features],
    )


def detected_capabilities(features: Sequence[DetectedFeature]) -> list[dict[str, str]]:
    """The same as entries of the "already has" list, added by code: the second step must not
    depend on the first model having copied them."""
    return [
        {"what": text, "kind": "detected on the website", "page": f.page_url}
        for f in features
        if (text := describe(f)) is not None
    ]


def visitor_block(visitor: Visitor) -> str:
    return json_block(
        "visitor",
        {
            "industry": INDUSTRIES[visitor.industry]["en"],
            "company_size_employees": visitor.company_size,
            "what_takes_the_most_time": visitor.pain_point or "",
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
