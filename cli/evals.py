"""`bv evals`: `run` is the assistant's golden set (spec 1 §7.3), `assessment` the report evals
(spec 2 §9)."""

import json
import re
import uuid
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml
from pydantic import ValidationError
from sqlalchemy import func, select

from agents.assistant.factory import make_retriever
from cli import deps
from cli.deps import SessionMaker, db_now, load_tenant
from cli.tenants import _fail, run_with_sessionmaker
from core.config import get_settings
from core.db.models import UsageEvent
from core.tenants.config import TenantConfig
from evals.assessment import calibration, run_report, snapshots
from evals.assessment import runner as assessment_runner
from evals.cases import EvalCase, load_cases
from evals.judge import DEFAULT_JUDGE_MODEL
from evals.report import calibrate, format_calibration, format_summary, summarize
from evals.runner import RunRecord, run_evals

app = typer.Typer(help="Evaluate the assistant against a golden set", no_args_is_help=True)

DEFAULT_DIR = Path("evals")


async def _cost_since(sessionmaker: SessionMaker, tenant_id: uuid.UUID, since: datetime) -> Decimal:
    async with sessionmaker() as s:
        total = await s.execute(
            select(func.coalesce(func.sum(UsageEvent.cost_eur), 0)).where(
                UsageEvent.tenant_id == tenant_id, UsageEvent.created_at >= since
            )
        )
        return Decimal(total.scalar_one())


def _with_model(cfg: TenantConfig, model: str, min_relevance: float) -> TenantConfig:
    retrieval = cfg.assistant.retrieval.model_copy(update={"min_relevance": min_relevance})
    assistant = cfg.assistant.model_copy(update={"model": model, "retrieval": retrieval})
    return cfg.model_copy(update={"assistant": assistant})


_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@app.command("assessment")
def assessment(
    slug: Annotated[str, typer.Argument(help="Tenant slug")],
    only: Annotated[
        list[str] | None, typer.Option("--only", help="Run only these case ids")
    ] = None,
    repeats: Annotated[int, typer.Option("--repeats", min=1, max=20, help="Runs per case")] = 1,
    label: Annotated[str | None, typer.Option("--label", help="Name of the output folder")] = None,
    budget_eur: Annotated[
        float,
        typer.Option("--budget-eur", min=0.0, help="Most this run may spend, judges included"),
    ] = assessment_runner.DEFAULT_BUDGET_EUR,
    include_holdout: Annotated[
        bool, typer.Option("--include-holdout", help="Also run the holdout cases")
    ] = False,
    rubric: Annotated[
        bool,
        typer.Option("--rubric/--no-rubric", help="Run the rubric (advisory) and narrow judges"),
    ] = True,
    blind: Annotated[
        bool,
        typer.Option("--blind", help="No judge runs at all: reports to be rated first"),
    ] = False,
    file: Annotated[
        Path, typer.Option("--file", help="Real cases (gitignored); synthetic ones are always on")
    ] = snapshots.LOCAL / "cases.yaml",
    snapshot_dir: Annotated[Path, typer.Option("--snapshots")] = snapshots.LOCAL / "snapshots",
    out: Annotated[Path, typer.Option("--out", help="Where runs are written")] = snapshots.LOCAL
    / "runs",
) -> None:
    """Run assessment cases through the real pipeline on frozen sites (spends LLM money).

    Holdout cases are skipped unless --include-holdout is given. Stops at the first credit,
    billing, rate-limit or budget error. Exits 1 if it stopped or any check failed.
    """
    label = label or datetime.now().strftime("%Y%m%d-%H%M%S")
    if not _LABEL.fullmatch(label):
        raise _fail("--label may hold letters, digits, '.', '_' and '-'")
    directory = out / label
    if directory.exists():
        raise _fail(f"{directory} exists: pick another --label")
    try:
        every = assessment_runner.load_all(file)
        cases = assessment_runner.select_cases(every, only or [], include_holdout)
        for case in cases:  # a missing snapshot must show before anything is spent
            assessment_runner.site_for(case, snapshot_dir)
    except (ValidationError, ValueError, yaml.YAMLError) as e:
        raise _fail(str(e)) from e
    if not file.exists():
        typer.secho(f"No {file}: synthetic cases only", fg=typer.colors.YELLOW)

    runs = len(cases) * repeats
    held = sum(c.holdout for c in cases)
    header = [
        f"Label: {label}",
        f"Cases: {len(cases)} ({held} holdout) x {repeats} = {runs} runs. "
        f"Budget EUR {budget_eur:.2f}.",
    ]
    typer.echo("\n".join(header))
    if blind:
        header.append("Blind: no judge runs.")
        typer.echo(header[-1])
        rates = (assessment_runner.TYPICAL_BLIND_EUR, assessment_runner.HIGH_BLIND_EUR)
    else:
        rates = (assessment_runner.TYPICAL_RUN_EUR, assessment_runner.HIGH_RUN_EUR)
    low, high = runs * rates[0], runs * rates[1]
    typer.echo(f"Estimated cost: EUR {low:.2f} to {high:.2f}")
    if high > budget_eur:
        typer.secho("The budget may end the run early.", fg=typer.colors.YELLOW)

    async def go(sessionmaker: SessionMaker) -> assessment_runner.RunOutcome:
        async with sessionmaker() as session:
            tenant_id, config = await load_tenant(session, slug)
        if config.assessment is None:
            raise _fail(f"'{slug}' has no assessment config")
        deps.DEPS.make_eval_llm(sessionmaker)  # a missing key shows before the first row

        def save(outcome: assessment_runner.RunOutcome) -> None:
            run_report.write(directory, outcome, header)
            r = outcome.records[-1]
            failed = ", ".join(c.name for c in r.failed_checks) or "checks pass"
            typer.echo(
                f"  {r.run_id:<34} {r.status:<12} EUR {r.report_cost_eur:.3f} "
                f"+ judge {r.judge_cost_eur:.3f}  warnings {len(r.warnings)}  {failed}"
            )

        return await assessment_runner.run_evals(
            cases,
            sessionmaker=sessionmaker,
            make_llm=lambda: deps.DEPS.make_eval_llm(sessionmaker),
            tenant_id=tenant_id,
            config=config,
            snapshot_dir=snapshot_dir,
            eur_per_usd=get_settings().eur_per_usd,
            repeats=repeats,
            budget_eur=budget_eur,
            rubric=rubric,
            blind=blind,
            on_record=save,
        )

    outcome = run_with_sessionmaker(go)
    run_report.write(directory, outcome, header)
    typer.echo("\n" + run_report.summary_markdown(outcome, header))
    typer.echo(f"Written to {directory}")
    if outcome.stopped or any(r.failed_checks for r in outcome.records):
        raise typer.Exit(code=1)


@app.command("judge")
def judge_run(
    slug: Annotated[str, typer.Argument(help="Tenant slug")],
    label: Annotated[str, typer.Option("--label", help="The saved run to judge")],
    name: Annotated[str, typer.Option("--name", help="Output file name")] = "judge",
    budget_eur: Annotated[float, typer.Option("--budget-eur", min=0.0)] = 3.0,
    review: Annotated[
        Path | None,
        typer.Option("--review", help="Marks to compare with (default: the run's review.yaml)"),
    ] = None,
    known_bad: Annotated[
        Path, typer.Option("--known-bad", help="Sentences the judge must list as invented")
    ] = snapshots.LOCAL / "judge_examples.yaml",
    file: Annotated[Path, typer.Option("--file")] = snapshots.LOCAL / "cases.yaml",
    snapshot_dir: Annotated[
        list[Path] | None,
        typer.Option("--snapshots", help="Tried in order until one matches the run's pages"),
    ] = None,
    runs: Annotated[Path, typer.Option("--runs")] = snapshots.LOCAL / "runs",
    rubric: Annotated[
        bool,
        typer.Option("--rubric/--no-rubric", help="The advisory rubric, and the known-bad set"),
    ] = True,
    invented_fact: Annotated[
        bool,
        typer.Option("--invented-fact/--no-invented-fact", help="The invented_fact list"),
    ] = True,
) -> None:
    """Run every judge on a saved run, next to the owner's review.yaml. Refuses while a holdout
    report is unrated.

    Spends LLM money. Stops at the first error.
    """
    if not _LABEL.fullmatch(name):
        raise _fail("--name may hold letters, digits, '.', '_' and '-'")
    directory = runs / label
    dirs = snapshot_dir or [snapshots.LOCAL / "snapshots"]
    try:
        cases = {c.id: c for c in assessment_runner.load_all(file)}
        reviews = calibration.load_review(review or directory / "review.yaml")
        # unmarked reports are the ones the owner left to the automatic checks
        items = [
            i
            for i in calibration.run_items(directory, cases)
            if i.name in reviews and reviews[i.name].invented_fact is not None
        ]
        if unrated := calibration.unrated_holdout(directory, reviews):
            raise ValueError(
                f"no judge runs before every holdout report has a rating and an invented_fact "
                f"mark in the review file; missing: {', '.join(unrated)}"
            )
        # the known-bad sentences are the rubric's
        bad = calibration.load_known_bad(known_bad) if rubric and known_bad.exists() else []
        bad_items = {b.id: calibration.known_bad_item(b, cases) for b in bad}
        for item in [*items, *bad_items.values()]:  # a missing site shows before any spending
            calibration.site_of(item, dirs)
    except (OSError, KeyError, StopIteration, ValueError, yaml.YAMLError) as e:
        raise _fail(str(e)) from e

    async def go(sessionmaker: SessionMaker) -> tuple[calibration.Results, str | None, float]:
        async with sessionmaker() as session:
            tenant_id, config = await load_tenant(session, slug)
        capped = await assessment_runner.capped_config(sessionmaker, tenant_id, config, budget_eur)
        llm = assessment_runner.MeteredLLM(
            deps.DEPS.make_eval_llm(sessionmaker), get_settings().eur_per_usd
        )
        results = calibration.Results(rubric=rubric)
        verdicts: dict[tuple[str, str], Any] = {}

        async def verdict_for(item: calibration.Item) -> Any:
            key = (item.case.id, item.report.model_dump_json())
            if key not in verdicts:
                verdicts[key] = await calibration.judge_item(
                    llm,
                    tenant_id,
                    item,
                    dirs,
                    monthly_budget_eur=capped.limits.monthly_budget_eur,
                )
                typer.echo(f"  judged {item.name}  (EUR {llm.cost(judge=True):.2f} so far)")
            return verdicts[key]

        try:
            for item in items:
                grade = await verdict_for(item) if rubric else None
                results.reviewed.append((item, reviews[item.name], grade))
                results.checked[item.name] = await calibration.narrow_item(
                    llm,
                    tenant_id,
                    item,
                    dirs,
                    monthly_budget_eur=capped.limits.monthly_budget_eur,
                    invented_fact=invented_fact,
                )
                if item.case.already_has:
                    results.existing[item.name] = await calibration.existing_item(
                        llm,
                        tenant_id,
                        item,
                        dirs,
                        monthly_budget_eur=capped.limits.monthly_budget_eur,
                    )
                typer.echo(f"  checked {item.name}  (EUR {llm.cost(judge=True):.2f} so far)")
            for entry in bad:
                found = await verdict_for(bad_items[entry.id])
                results.known_bad += [
                    (entry.id, s, calibration.caught(s, found, entry.mark) if found else None)
                    for s in entry.sentences
                ]
        except Exception as e:  # keep what was paid for
            return results, f"{type(e).__name__}: {str(e)[:300]}", llm.cost(judge=True)
        return results, None, llm.cost(judge=True)

    results, stopped, spent = run_with_sessionmaker(go)
    text = calibration.markdown(results)
    if stopped:
        text = f"**STOPPED: {stopped}**\n\n{text}"
    (directory / f"{name}.md").write_text(text, encoding="utf-8", newline="\n")
    raw = {
        i.name: {
            "rubric": j.model_dump(mode="json") if j else None,
            "narrow": n.model_dump(mode="json") if (n := results.checked.get(i.name)) else None,
        }
        for i, _, j in results.reviewed
    }
    (directory / f"{name}.json").write_text(
        json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n"
    )
    typer.echo(text.split("## Everything the judge listed")[0])
    typer.echo(f"Cost EUR {spent:.2f}. Written to {directory / name}.md")
    if stopped:
        raise typer.Exit(code=1)


@app.command("run")
def run(
    slug: Annotated[str, typer.Argument(help="Tenant slug")],
    file: Annotated[
        Path | None,
        typer.Option(
            "--file", exists=True, dir_okay=False, help="Eval YAML (default evals/<slug>.yaml)"
        ),
    ] = None,
    model: Annotated[
        list[str] | None,
        typer.Option(
            "--model", help="Answer/understand model; repeat to compare (default: tenant's)"
        ),
    ] = None,
    repeat: Annotated[int, typer.Option("--repeat", min=1, max=20, help="Runs per case")] = 1,
    judge_model: Annotated[str, typer.Option("--judge-model")] = DEFAULT_JUDGE_MODEL,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=8, help="Parallel runs (1 = honest TTFT)")
    ] = 1,
    only: Annotated[
        list[str] | None, typer.Option("--only", help="Run only these case ids")
    ] = None,
    json_out: Annotated[
        Path | None, typer.Option("--json", help="Write all run records to this file")
    ] = None,
) -> None:
    """Run the golden cases through the real pipeline: pass/fail, TTFT, cost, calibration.

    The relevance gate is off during the run; pass rates at the tenant's configured
    min_relevance (and at every other threshold) are simulated from the recorded relevance.
    Exits 1 if any model is below target (>= 90 % pass, 100 % injection cases).
    """
    path = file or DEFAULT_DIR / f"{slug}.yaml"
    if not path.exists():
        raise _fail(f"No eval file at {path}")
    try:
        cases: list[EvalCase] = load_cases(path)
    except (ValidationError, ValueError) as e:
        raise _fail(f"Invalid eval file {path}:\n{e}") from e
    if only:
        unknown = sorted(set(only) - {c.id for c in cases})
        if unknown:
            raise _fail(f"Unknown case ids: {unknown}")
        cases = [c for c in cases if c.id in only]

    async def go(sessionmaker: SessionMaker) -> bool:
        async with sessionmaker() as session:
            tenant_id, cfg = await load_tenant(session, slug)
        llm = deps.DEPS.make_llm(sessionmaker)
        retriever = make_retriever(sessionmaker, deps.DEPS.make_embedder(sessionmaker))
        configured = cfg.assistant.retrieval.min_relevance
        models = model or [cfg.assistant.model]

        all_records: list[RunRecord] = []
        ok = True
        for m in models:
            typer.echo(f"\nRunning {len(cases)} cases x {repeat} with {m} ...")
            since = await db_now(sessionmaker)

            def progress(rec: RunRecord) -> None:
                ttft = "-" if rec.ttft_s is None else f"{rec.ttft_s:.1f}s"
                typer.secho(f"  {rec.case_id:<28} {rec.behaviour:<10} ttft {ttft}", dim=True)

            records = await run_evals(
                cases,
                llm=llm,
                retriever=retriever,
                tenant_id=tenant_id,
                cfg=_with_model(cfg, m, 0.0),
                repeat=repeat,
                judge_model=judge_model,
                concurrency=concurrency,
                on_record=progress,
            )
            cost = await _cost_since(sessionmaker, tenant_id, since)
            summary = summarize(cases, records, m, configured)
            typer.echo("\n" + format_summary(summary, float(cost)))
            ok = ok and summary.meets_targets
            all_records += records

        typer.echo("\n" + format_calibration(calibrate(cases, all_records), configured))
        if json_out is not None:
            json_out.write_text(
                json.dumps([asdict(r) for r in all_records], ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            typer.echo(f"\nRecords written to {json_out}")
        return ok

    if not run_with_sessionmaker(go):
        raise typer.Exit(code=1)
