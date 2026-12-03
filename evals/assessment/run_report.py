"""The files of one eval run. They quote real sites, so they stay in the gitignored local folder."""

import json
from collections.abc import Sequence
from pathlib import Path
from statistics import mean
from typing import get_args

import yaml

from agents.assessment.schemas import Report
from evals.assessment import narrow
from evals.assessment.rubric import rates
from evals.assessment.runner import RunOutcome, RunRecord

REPORT_COST_TARGET_EUR = 0.15  # spec §9; reported, not enforced, until the owner decides


def _numbers(values: Sequence[int]) -> str:
    return ", ".join(f"#{v}" for v in values) or "none"


def _seconds(record: RunRecord) -> float:
    return sum(c.seconds for c in record.calls if c.operation.startswith("assessment_"))


def case_markdown(record: RunRecord) -> str:
    lines = [f"# {record.run_id}", ""]
    lines.append(f"Status: **{record.status}** {record.error_code or ''}".rstrip())
    lines += [f"- API error: {e}" for e in record.api_errors]
    lines.append("")
    lines.append("## Checks")
    lines += [
        f"- {'pass' if c.passed else '**FAIL**'}: {c.name}" + ("" if c.passed else f" ({c.detail})")
        for c in record.checks
    ]
    lines += ["", "## Warnings (text matches, can be wrong)"]
    lines += [f"- {w.name}: {w.detail}" for w in record.warnings] or ["- none"]
    if record.expectations:
        lines += ["", "## Expectations (not checked by code)"]
        lines += [f"- [ ] {e}" for e in record.expectations]
    if record.overlap:
        o = record.overlap
        lines += ["", "## Overlap with what the company has (judge not calibrated)"]
        lines.append(
            f"- {o.suggestions} suggestions; about something it has: {_numbers(o.overlapping)}"
        )
        lines.append(f"- the report says it builds on something: {_numbers(o.says_it_builds_on)}")
        lines.append(f"- chat assistant suggested: {_numbers(record.chat_suggestions)}")
        lines += [
            f"- **proposed as new** #{r['number']}: {r['item']} ({r['reason']})" for r in o.repeats
        ]
        lines += [
            f"- **detection gap** #{r['number']}: {r['item']} ({r['reason']}). The item is from "
            "the owner's own browsing, which the model cannot see: bad for the visitor, but not "
            "a prompt failure"
            for r in o.detection_gaps
        ]
        lines += [f"- **unfounded chat** #{r['number']}: {r['reason']}" for r in o.unfounded_chats]
        if o.error:
            lines.append(f"- no overlap verdict: {o.error}")
    if record.rubric:
        g = record.rubric
        lines += ["", f"## Rubric judge (advisory, never a gate): {g.rating}", g.reasoning]
        lines += [f"- **{c.mark}** {c.field}: {c.sentence} ({c.why})" for c in g.claims]
        lines += [f"- {w.kind} {w.field}: {w.sentence}" for w in g.weaknesses]
    if record.narrow:
        lines += ["", "## Narrow judges (for the owner to confirm; none of them is a gate)"]
        lines += narrow.markdown_lines(record.narrow)
    if record.result and record.result["kind"] == "report":
        lines += ["", *_report_lines(Report.model_validate(record.result))]
    elif record.result:
        lines += ["", "## Result", record.result["message"]]
    if record.profile:
        lines += ["", "## What the profile step says the company already has"]
        lines += [
            f"- {c['what']} <{c['evidence_url']}>" for c in record.profile["existing_digital"]
        ]
    lines += ["", "## Page text sent", "| page | sent | cut for room | repeats dropped |"]
    lines.append("|---|---|---|---|")
    lines += [
        f"| {p.url} | {len(p.sent)} | {len(p.cut)} | {p.repeated_chars} |" for p in record.pages
    ]
    lines += ["", "## Time and cost"]
    if record.crawl_seconds is not None:
        lines.append(f"- crawl, when the site was frozen: {record.crawl_seconds:.1f} s")
    lines += [
        f"- {c.operation}: {c.seconds:.1f} s, {c.input_tokens} in, {c.output_tokens} out, "
        f"EUR {c.cost_eur:.4f}"
        for c in record.calls
    ]
    lines.append(
        f"- report EUR {record.report_cost_eur:.4f}, judge EUR {record.judge_cost_eur:.4f}, "
        f"whole run {record.wall_seconds:.1f} s"
    )
    return "\n".join(lines) + "\n"


def _report_lines(report: Report) -> list[str]:
    lines = [f"## {report.title}", "", report.company_summary]
    for n, o in enumerate(report.opportunities, 1):
        lines += [
            "",
            f"### {n}. {o.process_name} [{o.package}] "
            f"{o.hours_per_week_min:g}–{o.hours_per_week_max:g} h/week",
            f"**Why:** {o.why_time_consuming}",
            "",
            f"**How:** {o.how_ai_helps}",
        ]
        if o.builds_on_existing:
            lines += ["", f"**Builds on:** {o.builds_on_existing}"]
        lines += ["", "Evidence: " + " ".join(o.evidence_urls)]
    lines += ["", f"**Pain point note:** {report.pain_point_note or '(empty)'}"]
    start = report.where_to_start
    lines += ["", f"**Where to start:** {start.process_name}. {start.reason}"]
    return lines


def summary_markdown(outcome: RunOutcome, header: Sequence[str] = ()) -> str:
    records = outcome.records
    lines = ["# Eval run", "", *header, ""]
    if outcome.stopped:
        lines += [f"**STOPPED: {outcome.stopped}**", f"Not run: {', '.join(outcome.not_run)}", ""]
    passed = sum(not r.failed_checks for r in records)
    lines.append(f"Checks passed in {passed} of {len(records)} runs.")
    if outcome.blind:
        lines.append("**Blind run: no judge has run.** Rate in review.yaml, then `bv evals judge`.")
    graded = [r for r in records if r.rubric]
    for label, synthetic in (("real sites", False), ("synthetic sites", True)):
        if group := [r.rubric for r in graded if r.synthetic == synthetic and r.rubric]:
            invented = sum(bool(g.invented_facts) for g in group)
            claims = sum(len(g.unsupported_claims) for g in group)
            lines.append(
                f"Rubric judge (advisory), {label}: {rates([g.rating for g in group])}; "
                f"invented facts in "
                f"{invented}/{len(group)}; unsupported claims: {claims}."
            )
    if checked := [r.narrow for r in records if r.narrow]:

        def total(name: narrow.JudgeName) -> str:
            return f"{name} {sum(len(n.of(name)) for n in checked)}"

        names = get_args(narrow.JudgeName)
        counts = ", ".join(total(n) for n in names if n not in narrow.ADVISORY)
        advisory = ", ".join(total(n) for n in narrow.ADVISORY)
        failed = sum(len(n.failed) for n in checked)
        lines.append(
            f"Narrow judges, findings to confirm: {counts}; no usable verdict: {failed}. "
            "The gate is the owner's rating and invented_fact mark."
        )
        lines.append(
            f"Advisory lists only: {advisory}. An empty invented_fact list does not mean that "
            "nothing is invented."
        )
    columns = (
        "run status checks-failed warnings suggestions overlap as-new gaps report-EUR model-s"
    ).split()
    lines += ["", f"| {' | '.join(columns)} |", "|---" * len(columns) + "|"]
    for r in records:
        o = r.overlap
        judged = o is not None and o.error is None
        cells = [
            r.run_id,
            r.status,
            ", ".join(c.name for c in r.failed_checks) or "-",
            str(len(r.warnings)),
            str(o.suggestions) if o else "-",
            str(len(o.overlapping)) if o and judged else "-",
            str(len(o.repeats)) if o and judged else "-",
            str(len(o.detection_gaps)) if o and judged else "-",
            f"{r.report_cost_eur:.3f}",
            f"{_seconds(r):.0f}",
        ]
        lines.append("| " + " | ".join(cells) + " |")

    lines += ["", "## Cost and time"]
    # small invented sites and "not enough information" results would pull the average down
    for label, synthetic in (("real sites", False), ("synthetic sites", True)):
        reports = [
            r
            for r in records
            if r.synthetic == synthetic and r.result and r.result["kind"] == "report"
        ]
        if not reports:
            continue
        costs = [r.report_cost_eur for r in reports]
        times = [_seconds(r) for r in reports]
        over = sum(c > REPORT_COST_TARGET_EUR for c in costs)
        lines.append(
            f"- per report, {label} ({len(reports)}): **average EUR {mean(costs):.3f}, max EUR "
            f"{max(costs):.3f}**; {over} over EUR {REPORT_COST_TARGET_EUR} (reported, not a "
            f"check); model time average {mean(times):.0f} s, max {max(times):.0f} s"
        )
    judge = sum(r.judge_cost_eur for r in records)
    lines.append(f"- judge EUR {judge:.3f}; whole run EUR {outcome.spent_eur:.2f}")
    if not outcome.blind:
        lines += ["", *_overlap_lines(records), "", *_chat_lines(records)]
    lines.append("")
    lines += ["## Warnings by kind"]
    kinds: dict[str, int] = {}
    for r in records:
        for w in r.warnings:
            kinds[w.name] = kinds.get(w.name, 0) + 1
    lines += [f"- {name}: {n}" for name, n in sorted(kinds.items())] or ["- none"]
    return "\n".join(lines) + "\n"


def _overlap_lines(records: Sequence[RunRecord]) -> list[str]:
    """Is the 3-suggestion minimum what pushes a digitalised company into re-proposals? If so,
    proposals "as new" would sit in the reports of the companies that have most, at the end."""
    lines = [
        "## Overlap with what the company has (judge not calibrated)",
        "| run | listed | suggestions | about something it has | proposed as new (positions) "
        "| detection gaps (positions) |",
        "|---|---|---|---|---|---|",
    ]
    for r in records:
        o = r.overlap
        if o is None or o.error:
            continue
        positions = _numbers([v["number"] for v in o.repeats])
        lines.append(
            f"| {r.run_id} | {r.listed_already_has} | {o.suggestions} | {len(o.overlapping)} "
            f"| {positions} | {_numbers([v['number'] for v in o.detection_gaps])} |"
        )
    return lines


def _chat_lines(records: Sequence[RunRecord]) -> list[str]:
    lines = [
        "## Chat assistant suggestions",
        "| case | runs | with a chat | judged as new | detection gap |",
        "|---|---|---|---|---|",
    ]
    by_case: dict[str, list[RunRecord]] = {}
    for r in records:
        by_case.setdefault(r.case_id, []).append(r)
    for case_id, runs in by_case.items():
        with_chat = [r for r in runs if r.chat_suggestions]
        rejected = sum(
            any(
                v["number"] in r.chat_suggestions
                for v in [*r.overlap.repeats, *r.overlap.unfounded_chats]
            )
            for r in with_chat
            if r.overlap
        )
        gaps = sum(
            any(v["number"] in r.chat_suggestions for v in r.overlap.detection_gaps)
            for r in with_chat
            if r.overlap
        )
        if with_chat or len(runs) > 1:
            lines.append(f"| {case_id} | {len(runs)} | {len(with_chat)} | {rejected} | {gaps} |")
    if len(lines) == 4:
        lines.append("| (none suggested) | | | | |")
    return lines


def review_yaml(records: Sequence[RunRecord]) -> str:
    entries = [
        {
            "run": r.run_id,
            "rating": "",  # good, acceptable or bad
            "invented_fact": "",  # yes or no
            "unsupported_claim": "",  # yes or no
            "notes": "",
            "expectations_met": {e: "" for e in r.expectations},
        }
        for r in records
    ]
    header = (
        "# Your review. rating: good | acceptable | bad. invented_fact and "
        "unsupported_claim: yes | no.\n"
        "# invented_fact: tools, services, channels or numbers the company has or uses, without\n"
        "# basis. unsupported_claim: assumed frequency, volume or manual effort.\n"
    )
    return header + yaml.safe_dump(entries, allow_unicode=True, sort_keys=False, width=100)


def write(directory: Path, outcome: RunOutcome, header: Sequence[str] = ()) -> None:
    """Called after every run, so a stopped or broken eval keeps what it paid for."""
    directory.mkdir(parents=True, exist_ok=True)

    def put(name: str, text: str) -> None:
        (directory / name).write_text(text, encoding="utf-8", newline="\n")

    for record in outcome.records:
        put(f"{record.run_id}.md", case_markdown(record))
        if cut := [p for p in record.pages if p.cut]:
            put(f"{record.run_id}-cut.txt", "\n\n".join(f"== {p.url}\n{p.cut}" for p in cut))
    results = {
        "blind": outcome.blind,
        "stopped": outcome.stopped,
        "not_run": outcome.not_run,
        "runs": [r.to_json() for r in outcome.records],
    }
    put("results.json", json.dumps(results, ensure_ascii=False, indent=1) + "\n")
    put("summary.md", summary_markdown(outcome, header))
    put("review.yaml", review_yaml(outcome.records))
