"""Assessment eval cases."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agents.assessment.industries import COMPANY_SIZES, INDUSTRIES, VISITOR_HAS
from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SitePage
from core.tenants.config import Lang

SYNTHETIC = Path(__file__).parent / "synthetic"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# Where a fact about the company comes from. The model sees only the crawled pages and what the
# detector finds in their HTML, so an item from the owner's own browsing is something it could
# not have known: repeating it is still bad for the visitor, but it is a detection gap and not
# a failure of the prompt, and results on it must not be used to tune the prompt.
Source = Literal["snapshot", "owner_browser"]


class AlreadyHas(_Strict):
    text: str
    source: Source = "snapshot"

    @model_validator(mode="before")
    @classmethod
    def _plain_text_is_from_the_snapshot(cls, value: object) -> object:
        return {"text": value} if isinstance(value, str) else value


class Page(_Strict):
    url: str
    title: str
    language: str = "fi"
    text: str


class Case(_Strict):
    # also a file name: the case's snapshot
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    url: str
    industry: str
    company_size: str
    pain_point: str | None = None
    visitor_has: list[str] = Field(default_factory=list)  # ticked in the form
    language: Lang = "fi"  # of the report, not of the site
    expect: Literal["ready", "insufficient"] = "ready"
    forbidden: list[str] = Field(default_factory=list)  # must not appear in the report
    # never tuned against: no reports and no prompt changes before the final review
    holdout: bool = False
    # what else a good report does or avoids, in plain sentences: judged, not string-matched
    expectations: list[str] = Field(default_factory=list)
    # what the company already has digitally: the report must not propose any of it
    # a plain string is from the snapshot; `{text, source: owner_browser}` is not
    already_has: list[AlreadyHas] = Field(default_factory=list)
    pages: list[Page] = Field(default_factory=list)  # synthetic cases carry their site
    features: list[DetectedFeature] = Field(default_factory=list)  # synthetic cases only
    ground_truth: str | None = None  # for comparing by hand

    @field_validator("industry")
    @classmethod
    def _known_industry(cls, value: str) -> str:
        if value not in INDUSTRIES:
            raise ValueError(f"not a form industry; one of: {', '.join(INDUSTRIES)}")
        return value

    @field_validator("visitor_has")
    @classmethod
    def _known_has(cls, value: list[str]) -> list[str]:
        if unknown := [v for v in value if v not in VISITOR_HAS]:
            raise ValueError(f"not in the form's list: {', '.join(unknown)}")
        return value

    @field_validator("company_size")
    @classmethod
    def _known_size(cls, value: str) -> str:
        if value not in COMPANY_SIZES:
            raise ValueError(f"not a form company size; one of: {', '.join(COMPANY_SIZES)}")
        return value

    @property
    def already_has_texts(self) -> list[str]:
        return [item.text for item in self.already_has]

    def site_pages(self) -> list[SitePage]:
        return [SitePage(**p.model_dump()) for p in self.pages]


def load_cases(path: Path) -> list[Case]:
    cases = [Case.model_validate(c) for c in yaml.safe_load(path.read_text(encoding="utf-8"))]
    ids = [c.id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate case ids in {path}")
    return cases
