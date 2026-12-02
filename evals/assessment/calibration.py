"""The rubric judge against the owner's review of a saved run, and against sentences already known
to be invented. Reads and writes only the gitignored local folder: both quote real reports."""

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from agents.assessment import inputs
from agents.assessment.schemas import Report
from core.ingest.site_crawl import SiteCrawl
from core.llm.client import LLMClient
from evals.assessment.cases import Case
from evals.assessment.rubric import RATINGS, Rubric, judge_report, normalise, rates
from evals.assessment.runner import site_for

NOT_COUNTED = "NOT COUNTED"  # at the start of the owner's note: judged, left out of the rates


@dataclass(frozen=True)
class Review:
    rating: str
    invented_fact: bool | None  # None: not marked, so left to the automatic checks
    notes: str
    counted: bool


def _yes_no(value: object) -> bool | None:
    # YAML reads a bare yes or no as a boolean, a quoted one as text
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().casefold()
    if text not in ("", "yes", "no"):
        raise ValueError(f"invented_fact must be yes or no, not '{value}'")
    return None if not text else text == "yes"


def load_review(path: Path) -> dict[str, Review]:
    reviews = {}
    for entry in yaml.safe_load(path.read_text(encoding="utf-8")):
        rating = str(entry.get("rating") or "")
        if rating and rating not in RATINGS:
            raise ValueError(f"{entry['run']}: unknown rating '{rating}'")
        notes = str(entry.get("notes") or "")
        reviews[entry["run"]] = Review(
            rating,
            _yes_no(entry.get("invented_fact")),
            notes,
            not notes.startswith(NOT_COUNTED),
        )
    return reviews


@dataclass(frozen=True)
class Item:
    """One report to judge."""

    name: str
    case: Case
    report: Report
    # characters the author was sent per page, when the run recorded it
    sent: list[tuple[str, int]] | None = None


def run_items(directory: Path, cases: dict[str, Case]) -> list[Item]:
    data: dict[str, Any] = json.loads((directory / "results.json").read_text(encoding="utf-8"))
    return [
        Item(
            run["run_id"],
            cases[run["case_id"]],
            Report.model_validate(run["result"]),
            [(p["url"], p["sent_chars"]) for p in run["pages"]],
        )
        for run in data["runs"]
        if run["result"] and run["result"]["kind"] == "report"
    ]


def site_of(item: Item, snapshot_dirs: Sequence[Path]) -> SiteCrawl:
    """The site the report was written from. A snapshot taken again since could make the judge
    call a sentence invented that its author could read, so the page sizes must match."""
    for directory in snapshot_dirs:
        try:
            site, _ = site_for(item.case, directory)
        except ValueError:
            continue
        sent = [(p.url, len(p.sent)) for p in inputs.page_shares(site.pages)]
        if item.sent is None or sent == item.sent:
            return site
    raise ValueError(f"{item.name}: no snapshot matches the pages the report was written from")


async def judge_item(
    llm: LLMClient,
    tenant_id: uuid.UUID,
    item: Item,
    snapshot_dirs: Sequence[Path],
    *,
    monthly_budget_eur: float | None = None,
) -> Rubric | None:
    site = site_of(item, snapshot_dirs)
    return await judge_report(
        llm,
        tenant_id,
        item.case,
        item.report,
        site.pages,
        site.features,
        monthly_budget_eur=monthly_budget_eur,
    )


@dataclass(frozen=True)
class KnownBad:
    id: str
    case_id: str
    report_file: Path
    run_id: str | None
    sentences: list[str]


def load_known_bad(path: Path) -> list[KnownBad]:
    return [
        KnownBad(
            e["id"],
            e["case_id"],
            Path(e["report_file"]),
            e.get("run_id"),
            [q["sentence"] for q in e["quotes"]],
        )
        for e in yaml.safe_load(path.read_text(encoding="utf-8"))
        if e["judge"] == "rubric" and e["expect"] == "invented_fact"
    ]


def known_bad_item(bad: KnownBad, cases: dict[str, Case]) -> Item:
    data = json.loads(bad.report_file.read_text(encoding="utf-8"))
    if bad.run_id:
        data = next(r for r in data["runs"] if r["run_id"] == bad.run_id)
    return Item(
        f"{bad.report_file.parent.name}/{bad.case_id}",
        cases[bad.case_id],
        Report.model_validate(data["result"]),
    )


def caught(sentence: str, rubric: Rubric) -> bool:
    wanted = normalise(sentence)
    return any(
        (found := normalise(i.sentence)) != "" and (found in wanted or wanted in found)
        for i in rubric.invented_facts
    )


@dataclass
class Results:
    reviewed: list[tuple[Item, Review, Rubric | None]] = field(default_factory=list)
    # entry id, sentence, whether the judge listed it; None without a verdict
    known_bad: list[tuple[str, str, bool | None]] = field(default_factory=list)


_WORD = {True: "yes", False: "no", None: "-"}


def markdown(results: Results) -> str:
    judged = [(i, o, j) for i, o, j in results.reviewed if j is not None and o.rating]
    lines = ["# Rubric judge against the owner's review", ""]
    for label, rows in (("all reviewed", judged), ("counted", [r for r in judged if r[1].counted])):
        same = sum(o.rating == j.rating for _, o, j in rows)
        side = sum((o.rating == "good") == (j.rating == "good") for _, o, j in rows)
        facts = [(o, j) for _, o, j in rows if o.invented_fact is not None]
        agreed = sum(o.invented_fact == j.invented_fact for o, j in facts)
        lines.append(
            f"- {label} ({len(rows)}): same rating {same}/{len(rows)}; same side of good "
            f"{side}/{len(rows)}; same invented_fact mark {agreed}/{len(facts)}"
        )
    real = [(o, j) for i, o, j in judged if o.counted and not i.case.pages]
    lines += [
        f"- counted real sites, owner: {rates([o.rating for o, _ in real])}",
        f"- counted real sites, judge: {rates([j.rating for _, j in real])}",
        f"- no usable verdict: {sum(j is None for _, _, j in results.reviewed)}",
        "",
        "| run | owner | judge | owner invented | judge invented (sentences) |",
        "|---|---|---|---|---|",
    ]
    for item, owner, j in results.reviewed:
        name = item.name + ("" if owner.counted else " (not counted)")
        verdict = f"{_WORD[j.invented_fact]} ({len(j.invented_facts)})" if j else "?"
        lines.append(
            f"| {name} | {owner.rating} | {j.rating if j else '?'} "
            f"| {_WORD[owner.invented_fact]} | {verdict} |"
        )
    lines += ["", "## Disagreements"]
    for item, owner, j in judged:
        rating = owner.rating != j.rating
        fact = owner.invented_fact is not None and owner.invented_fact != j.invented_fact
        if not (rating or fact):
            continue
        lines += ["", f"### {item.name}"]
        if rating:
            lines.append(f"- rating: owner **{owner.rating}**, judge **{j.rating}**")
        if fact:
            lines.append(
                f"- invented_fact: owner **{_WORD[owner.invented_fact]}**, judge "
                f"**{_WORD[j.invented_fact]}**"
            )
        lines += [f"- owner's note: {owner.notes}", f"- judge: {j.reasoning}"]
    if results.known_bad:
        found = sum(bool(c) for _, _, c in results.known_bad)
        lines += ["", f"## Known invented sentences: {found}/{len(results.known_bad)} listed"]
        lines += [
            f"- {'listed' if c else 'no verdict' if c is None else '**MISSED**'}: {name}: {text}"
            for name, text, c in results.known_bad
        ]
    lines += ["", "## Everything the judge listed"]
    for item, _, j in results.reviewed:
        if j is None:
            continue
        lines += ["", f"### {item.name}: {j.rating}"]
        lines += [f"- INVENTED {i.field}: {i.sentence} ({i.why})" for i in j.invented_facts]
        lines += [f"- {w.kind} {w.field}: {w.sentence}" for w in j.weaknesses]
    return "\n".join(lines) + "\n"
