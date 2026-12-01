"""Assessment eval cases."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SitePage
from core.tenants.config import Lang

SYNTHETIC = Path(__file__).parent / "synthetic"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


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
    language: Lang = "fi"  # of the report, not of the site
    expect: Literal["ready", "insufficient"] = "ready"
    forbidden: list[str] = Field(default_factory=list)  # must not appear in the report
    # never tuned against: no reports and no prompt changes before the final review
    holdout: bool = False
    # what the company already has digitally: the report must not propose any of it
    already_has: list[str] = Field(default_factory=list)
    pages: list[Page] = Field(default_factory=list)  # synthetic cases carry their site
    features: list[DetectedFeature] = Field(default_factory=list)  # synthetic cases only
    ground_truth: str | None = None  # for comparing by hand

    def site_pages(self) -> list[SitePage]:
        return [SitePage(**p.model_dump()) for p in self.pages]


def load_cases(path: Path) -> list[Case]:
    cases = [Case.model_validate(c) for c in yaml.safe_load(path.read_text(encoding="utf-8"))]
    ids = [c.id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate case ids in {path}")
    return cases
