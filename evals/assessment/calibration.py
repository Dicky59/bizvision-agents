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
from evals.assessment import narrow
from evals.assessment.cases import Case
from evals.assessment.quotes import normalise
from evals.assessment.rubric import RATINGS, Rubric, judge_report, rates
from evals.assessment.runner import site_for

NOT_COUNTED = "NOT COUNTED"  # at the start of the owner's note: judged, left out of the rates


@dataclass(frozen=True)
class Review:
    rating: str
    invented_fact: bool | None  # None: not marked, so left to the automatic checks
    notes: str
    counted: bool
    unsupported_claim: bool | None = None


def _yes_no(value: object, name: str) -> bool | None:
    # YAML reads a bare yes or no as a boolean, a quoted one as text
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().casefold()
    if text not in ("", "yes", "no"):
        raise ValueError(f"{name} must be yes or no, not '{value}'")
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
            _yes_no(entry.get("invented_fact"), "invented_fact"),
            notes,
            not notes.startswith(NOT_COUNTED),
            _yes_no(entry.get("unsupported_claim"), "unsupported_claim"),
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


async def narrow_item(
    llm: LLMClient,
    tenant_id: uuid.UUID,
    item: Item,
    snapshot_dirs: Sequence[Path],
    *,
    monthly_budget_eur: float | None = None,
) -> narrow.Narrow:
    site = site_of(item, snapshot_dirs)
    return await narrow.judge_narrow(
        llm,
        tenant_id,
        item.case,
        item.report,
        site.pages,
        site.features,
        monthly_budget_eur=monthly_budget_eur,
    )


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
    mark: str = "invented_fact"


def load_known_bad(path: Path) -> list[KnownBad]:
    return [
        KnownBad(
            e["id"],
            e["case_id"],
            Path(e["report_file"]),
            e.get("run_id"),
            [q["sentence"] for q in e["quotes"]],
            e["expect"],
        )
        for e in yaml.safe_load(path.read_text(encoding="utf-8"))
        if e["judge"] == "rubric" and e["expect"] in ("invented_fact", "unsupported_claim")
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


def caught(sentence: str, rubric: Rubric, mark: str = "invented_fact") -> bool:
    """Listed, and under the expected mark."""
    wanted = normalise(sentence)
    return any(
        (found := normalise(i.sentence)) != "" and (found in wanted or wanted in found)
        for i in rubric.claims
        if i.mark == mark
    )


@dataclass
class Results:
    reviewed: list[tuple[Item, Review, Rubric | None]] = field(default_factory=list)
    # entry id, sentence, whether the judge listed it; None without a verdict
    known_bad: list[tuple[str, str, bool | None]] = field(default_factory=list)
    checked: dict[str, narrow.Narrow] = field(default_factory=dict)  # by run name


_WORD = {True: "yes", False: "no", None: "-"}


MARKS = ("invented_fact", "unsupported_claim")


def _owner(review: Review, mark: str) -> bool | None:
    return review.invented_fact if mark == "invented_fact" else review.unsupported_claim


def _judge(rubric: Rubric, mark: str) -> bool:
    return any(c.mark == mark for c in rubric.claims)


def markdown(results: Results) -> str:
    judged = [(i, o, j) for i, o, j in results.reviewed if j is not None and o.rating]
    lines = ["# Judges against the owner's review", ""]
    lines += ["The rubric rating is advisory, never a gate.", ""]
    for label, rows in (("all reviewed", judged), ("counted", [r for r in judged if r[1].counted])):
        same = sum(o.rating == j.rating for _, o, j in rows)
        side = sum((o.rating == "good") == (j.rating == "good") for _, o, j in rows)
        parts = [f"same rating {same}/{len(rows)}", f"same side of good {side}/{len(rows)}"]
        for mark in MARKS:
            pairs = [(_owner(o, mark), _judge(j, mark)) for _, o, j in rows]
            marked = [(a, b) for a, b in pairs if a is not None]
            parts.append(f"same {mark} mark {sum(a == b for a, b in marked)}/{len(marked)}")
        lines.append(f"- {label} ({len(rows)}): {'; '.join(parts)}")
    real = [(o, j) for i, o, j in judged if o.counted and not i.case.pages]
    claims = sum(len(j.unsupported_claims) for _, _, j in judged)
    invented = [i.name for i, _, j in judged if j.invented_facts]
    lines += [
        f"- counted real sites, owner: {rates([o.rating for o, _ in real])}",
        f"- counted real sites, judge: {rates([j.rating for _, j in real])}",
        f"- judge, invented_fact: {len(invented)} reports with one "
        f"({', '.join(invented) or 'none'}); unsupported claims in the run: {claims}",
        f"- no usable verdict: {sum(j is None for _, _, j in results.reviewed)}",
        "",
        "| run | owner | judge | owner invented/unsupported | judge invented/unsupported (count) |",
        "|---|---|---|---|---|",
    ]
    for item, owner, j in results.reviewed:
        name = item.name + ("" if owner.counted else " (not counted)")
        verdict = f"{len(j.invented_facts)}/{len(j.unsupported_claims)}" if j else "?"
        lines.append(
            f"| {name} | {owner.rating} | {j.rating if j else '?'} "
            f"| {_WORD[owner.invented_fact]}/{_WORD[owner.unsupported_claim]} | {verdict} |"
        )
    lines += ["", "## Disagreements"]
    for item, owner, j in judged:
        found = []
        if owner.rating != j.rating:
            found.append(f"- rating: owner **{owner.rating}**, judge **{j.rating}**")
        for mark in MARKS:
            mine, theirs = _owner(owner, mark), _judge(j, mark)
            if mine is not None and mine != theirs:
                found.append(f"- {mark}: owner **{_WORD[mine]}**, judge **{_WORD[theirs]}**")
        if found:
            lines += ["", f"### {item.name}", *found]
            lines += [f"- owner's note: {owner.notes}", f"- judge: {j.reasoning}"]
    if results.known_bad:
        found = sum(bool(c) for _, _, c in results.known_bad)
        lines += ["", f"## Known bad sentences: {found}/{len(results.known_bad)} listed"]
        lines += [
            f"- {'listed' if c else 'no verdict' if c is None else '**MISSED**'}: {name}: {text}"
            for name, text, c in results.known_bad
        ]
    if results.checked:
        lines += ["", "## Narrow judges (for the owner to confirm)"]
        for item, owner, _ in results.reviewed:
            if (found := results.checked.get(item.name)) is None:
                continue
            mine = _WORD[owner.invented_fact]
            lines += ["", f"### {item.name} (owner's invented_fact: {mine})"]
            lines += narrow.markdown_lines(found)
    lines += ["", "## Everything the judge listed"]
    for item, _, j in results.reviewed:
        if j is None:
            continue
        lines += ["", f"### {item.name}: {j.rating}"]
        lines += [f"- {c.mark.upper()} {c.field}: {c.sentence} ({c.why})" for c in j.claims]
        lines += [f"- {w.kind} {w.field}: {w.sentence}" for w in j.weaknesses]
    return "\n".join(lines) + "\n"
