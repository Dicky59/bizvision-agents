"""Frozen crawls of the real eval sites, so a changing live site does not change a result.

They hold public pages, which can contain personal data: they stay in the gitignored
`evals/assessment/local/` and are deleted after launch or when refreshed.
"""

from datetime import datetime
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict

from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SiteCrawl, SitePage, cache_key, site_domain

LOCAL = Path("evals/assessment/local")

# a site we could not read says nothing about the report, so it is not frozen
SnapshotOutcome = Literal["ok", "no_content"]
SNAPSHOT_OUTCOMES: tuple[str, ...] = get_args(SnapshotOutcome)


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    url: str  # the normalised submitted address
    taken_at: datetime
    outcome: SnapshotOutcome
    pages: list[SitePage]
    features: list[DetectedFeature]
    elapsed_s: float
    timed_out: bool

    def to_crawl(self) -> SiteCrawl:
        return SiteCrawl(
            url=self.url,
            cache_key=cache_key(self.url),
            domain=site_domain(self.url),
            outcome=self.outcome,
            pages=list(self.pages),
            failures=[],
            timed_out=self.timed_out,
            elapsed_s=self.elapsed_s,
            features=list(self.features),
        )


def from_crawl(case_id: str, crawl: SiteCrawl, taken_at: datetime) -> Snapshot:
    """Raises ValidationError for an outcome that is not frozen."""
    return Snapshot.model_validate(
        {
            "case_id": case_id,
            "url": crawl.url,
            "taken_at": taken_at,
            "outcome": crawl.outcome,
            "pages": crawl.pages,
            "features": crawl.features,
            "elapsed_s": crawl.elapsed_s,
            "timed_out": crawl.timed_out,
        }
    )


def path_for(directory: Path, case_id: str) -> Path:
    return directory / f"{case_id}.json"


def save(directory: Path, snapshot: Snapshot, *, force: bool = False) -> Path:
    """Raises FileExistsError rather than replace a snapshot without `force`."""
    directory.mkdir(parents=True, exist_ok=True)
    path = path_for(directory, snapshot.case_id)
    with path.open("w" if force else "x", encoding="utf-8", newline="\n") as f:
        f.write(snapshot.model_dump_json(indent=1) + "\n")
    return path


def load(path: Path) -> Snapshot:
    return Snapshot.model_validate_json(path.read_text(encoding="utf-8"))
