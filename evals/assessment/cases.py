"""Assessment eval cases."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from core.ingest.site_crawl import SitePage

SYNTHETIC = Path(__file__).parent / "synthetic"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(_Strict):
    url: str
    title: str
    language: str = "fi"
    text: str


class Case(_Strict):
    id: str
    url: str
    industry: str
    company_size: str
    pain_point: str | None = None
    # what the company already has digitally: the report must not propose any of it
    already_has: list[str] = Field(default_factory=list)
    pages: list[Page] = Field(default_factory=list)  # synthetic cases carry their site
    ground_truth: str | None = None  # for comparing by hand

    def site_pages(self) -> list[SitePage]:
        return [SitePage(**p.model_dump()) for p in self.pages]


def load_cases(path: Path) -> list[Case]:
    cases = [Case.model_validate(c) for c in yaml.safe_load(path.read_text(encoding="utf-8"))]
    ids = [c.id for c in cases]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate case ids in {path}")
    return cases
