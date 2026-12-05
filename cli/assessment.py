"""`bv assessment ...`: phase 2 tooling.

`crawl` is a dry run of what the assessment would read from a website: no database, no tenant,
no API keys. It applies the same URL rules and limits as a visitor-submitted URL.

`snapshot` freezes the crawls of the real eval sites into gitignored files. Like `crawl`, it
needs no database or API keys.

`run` makes a whole assessment for a tenant, as the API will: it stores a row and spends money.
"""

import asyncio
import hashlib
import json
import secrets
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, get_args

import typer
import yaml
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment.industries import (
    COMPANY_SIZES,
    INDUSTRIES,
    MAX_PAIN_POINT_CHARS,
    VISITOR_HAS,
)
from agents.assessment.pipeline import PipelineResult, run_assessment
from agents.assessment.schemas import Report
from cli import deps
from cli.tenants import _fail, run_with_sessionmaker
from core.assessments import repository as repo
from core.assessments.emails import send_due_reminders, send_pending_report_emails
from core.ingest.crawler import preview
from core.ingest.errors import UnsafeUrl
from core.ingest.safety import parse_visitor_url
from core.ingest.site_crawl import SITE_MAX_PAGES, SiteCrawl, crawl_site, site_domain
from core.llm.pricing import get_model_info
from core.tenants.config import Lang
from evals.assessment import snapshots
from evals.assessment.cases import Case, load_cases

app = typer.Typer(help="Assessment tool (phase 2)", no_args_is_help=True)


def _printable(text: str) -> str:
    """Titles and page text come from a stranger's site: no terminal escape sequences."""
    return "".join(c for c in text if c.isprintable())


def _report(result: SiteCrawl) -> None:
    typer.echo(f"URL:       {_printable(result.url)}")
    typer.echo(f"Cache key: {_printable(result.cache_key)}")
    for number, page in enumerate(result.pages, 1):
        typer.echo(f"\n[{number}] {_printable(page.url)}")
        typer.echo(f"  title: {_printable(page.title) or '(none)'}")
        typer.echo(f"  language: {page.language or '?'}   chars: {len(page.text)}")
        typer.echo(f"  {_printable(preview(page.text))}")
    typer.echo("\nDetected in the HTML (finding nothing proves nothing):")
    for f in result.features:
        if f.kind == "script":
            continue  # listed below: for the owner only
        what = " ".join(filter(None, [f.kind, f.purpose, f.vendor and f"({f.vendor})"]))
        possible = "  [possible, unrecognised]" if f.certainty == "possible" else ""
        typer.echo(f"  {what}{possible}  <{_printable(f.page_url)}>")
    if not any(f.kind != "script" for f in result.features):
        typer.echo("  (nothing)")
    if hosts := _script_hosts(result):
        typer.echo(f"\nOther third-party script hosts (for you to look at): {hosts}")
    for url, reason in result.skipped:
        typer.echo(f"\n[skipped: {reason}] {_printable(url)}")
    for failure in result.failures:
        typer.echo(f"\n[failed] {_printable(failure.url)}")
        typer.echo(f"  {_printable(failure.reason)}")
    chars = sum(len(p.text) for p in result.pages)
    typer.echo(
        f"\nOutcome: {result.outcome}   pages: {len(result.pages)}   chars: {chars}   "
        f"time: {result.elapsed_s:.1f} s"
    )
    if result.timed_out:
        typer.echo("Deadline reached: the crawl is partial.")
    typer.echo(f"Cacheable: {'yes' if result.cacheable else 'no'}")


@app.command("crawl")
def crawl_cmd(
    url: Annotated[str, typer.Option("--url", help="Website address, as a visitor would type it")],
    max_pages: Annotated[int, typer.Option(min=1, max=SITE_MAX_PAGES)] = SITE_MAX_PAGES,
) -> None:
    """Dry run: show the pages the assessment would read. Exits 1 if nothing was readable."""
    try:
        visitor_url = parse_visitor_url(url)
    except UnsafeUrl as e:
        raise _fail(f"URL not accepted: {e}") from e

    async def run() -> SiteCrawl:
        async with deps.DEPS.make_visitor_client() as client:
            return await crawl_site(
                visitor_url,
                client,
                resolver=deps.DEPS.resolver,
                delay=deps.DEPS.delay,
                max_pages=max_pages,
            )

    result = asyncio.run(run())
    _report(result)
    if result.outcome != "ok":
        raise typer.Exit(code=1)


def _script_hosts(result: SiteCrawl) -> str:
    return ", ".join(sorted({f.vendor for f in result.features if f.kind == "script" and f.vendor}))


def _snapshot_line(case_id: str, result: SiteCrawl) -> str:
    languages = Counter(page.language or "?" for page in result.pages)
    spoken = ", ".join(f"{name} {n}" for name, n in languages.most_common()) or "-"
    features = ", ".join(
        sorted(
            {
                " ".join(filter(None, [f.kind, f.purpose, f.vendor]))
                + (" [possible]" if f.certainty == "possible" else "")
                for f in result.features
                if f.kind != "script"
            }
        )
    )
    cut = "  (cut off by the deadline)" if result.timed_out else ""
    line = (
        f"{case_id}: {result.outcome}  pages {len(result.pages)}  languages: {spoken}  "
        f"features: {features or '-'}  {result.elapsed_s:.1f} s{cut}"
    )
    line = _printable(line)
    if hosts := _script_hosts(result):
        line += "\n" + _printable(f"  unrecognised third-party scripts: {hosts}")
    return line


@app.command("snapshot")
def snapshot_cmd(
    file: Annotated[
        Path, typer.Option("--file", exists=True, dir_okay=False, help="Eval cases (YAML)")
    ] = snapshots.LOCAL / "cases.yaml",
    out: Annotated[Path, typer.Option("--out", help="Snapshot folder")] = snapshots.LOCAL
    / "snapshots",
    only: Annotated[list[str] | None, typer.Option("--only", help="Only these case ids")] = None,
    force: Annotated[bool, typer.Option("--force", help="Replace existing snapshots")] = False,
) -> None:
    """Freeze the crawl of each real eval site, with the limits of a real assessment.
    Existing snapshots are kept. Exits 1 if a site could not be read."""
    try:
        cases = load_cases(file)
    except (ValidationError, ValueError, yaml.YAMLError) as e:
        raise _fail(f"Invalid case file {file}:\n{e}") from e
    if only:
        unknown = sorted(set(only) - {c.id for c in cases})
        if unknown:
            raise _fail(f"Unknown case ids: {unknown}")
        cases = [c for c in cases if c.id in only]
    # a synthetic case carries its own pages: there is nothing to crawl
    cases = [c for c in cases if not c.pages]

    async def take(case: Case) -> bool:
        try:
            visitor_url = parse_visitor_url(case.url)
        except UnsafeUrl as e:
            typer.echo(f"{case.id}: URL not accepted: {e}")
            return False
        async with deps.DEPS.make_visitor_client() as client:
            result = await crawl_site(
                visitor_url, client, resolver=deps.DEPS.resolver, delay=deps.DEPS.delay
            )
        typer.echo(_snapshot_line(case.id, result))
        if result.outcome not in snapshots.SNAPSHOT_OUTCOMES:
            for failure in result.failures:
                typer.echo(_printable(f"  [failed] {failure.url}: {failure.reason}"))
            typer.echo("  not saved")
            return False
        snapshot = snapshots.from_crawl(case.id, result, datetime.now(UTC))
        snapshots.save(out, snapshot, force=force)
        return True

    async def run() -> list[str]:
        failed = []
        for case in cases:  # one site at a time
            if snapshots.path_for(out, case.id).exists() and not force:
                typer.echo(f"{case.id}: snapshot exists, kept (--force replaces it)")
            elif not await take(case):
                failed.append(case.id)
        return failed

    if failed := asyncio.run(run()):
        typer.echo(f"\nNot saved: {', '.join(failed)}")
        raise typer.Exit(code=1)


def _print_report(report: Report) -> None:
    def line(text: str = "") -> None:
        typer.echo(_printable(text))

    line(report.title)
    line()
    line(report.company_summary)
    for number, o in enumerate(report.opportunities, 1):
        line()
        line(f"{number}. {o.process_name}  [{o.package}: {o.package_name}]")
        line(f"   {o.hours_per_week_min:g}–{o.hours_per_week_max:g} h/week (estimate)")
        line(f"   Why: {o.why_time_consuming}")
        line(f"   How: {o.how_ai_helps}")
        if o.builds_on_existing:
            line(f"   Builds on: {o.builds_on_existing}")
        for url in o.evidence_urls:
            line(f"   Evidence: {url}")
    if report.pain_point_note:
        line()
        line(f"About what takes your time: {report.pain_point_note}")
    line()
    line(f"Where to start: {report.where_to_start.process_name}")
    line(f"   {report.where_to_start.reason}")
    line()
    line(f"{report.next_step.text} {report.next_step.audit_url}")
    line(report.honest_note)


def _print_result(result: PipelineResult) -> None:
    if result.profile is not None:
        typer.echo("Already has (from the profile, not shown to the visitor):")
        for c in result.profile.existing_digital:
            offered = f", used by: {c.used_by}"
            typer.echo(_printable(f"  - {c.what} ({c.kind}{offered}) <{c.evidence_url}>"))
        if not result.profile.existing_digital:
            typer.echo("  (nothing found)")
        typer.echo("")
    if result.report is not None:
        _print_report(result.report)
    elif result.insufficient is not None:
        typer.echo(result.insufficient.message)
    cached = " (cached)" if result.cached else ""
    typer.echo(
        f"\nStatus: {result.status}{f' ({result.error_code})' if result.error_code else ''}   "
        f"pages: {result.pages}{cached}   cost: EUR {result.cost_eur:.5f}"
    )


@app.command("run")
def run_cmd(
    slug: Annotated[str, typer.Argument(help="Tenant slug")],
    url: Annotated[str, typer.Option("--url", help="Website address, as a visitor would type it")],
    industry: Annotated[str, typer.Option(help=f"One of: {', '.join(INDUSTRIES)}")],
    size: Annotated[str, typer.Option(help=f"Employees: {', '.join(COMPANY_SIZES)}")],
    pain: Annotated[str | None, typer.Option(help="What takes the most time?")] = None,
    language: Annotated[str, typer.Option(help="Report language: fi or en")] = "fi",
    has: Annotated[
        list[str] | None,
        typer.Option(help=f"The site already has, repeatable: {', '.join(VISITOR_HAS)}"),
    ] = None,
    model: Annotated[str | None, typer.Option(help="Override the configured model")] = None,
    no_cache: Annotated[bool, typer.Option("--no-cache", help="Crawl again")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the stored result")] = False,
) -> None:
    """Make an assessment: stores a row (kept 7 days) and spends LLM money. Exits 1 if it
    failed."""
    try:
        visitor_url = parse_visitor_url(url)
    except UnsafeUrl as e:
        raise _fail(f"URL not accepted: {e}") from e
    if industry not in INDUSTRIES:
        raise _fail(f"Unknown industry '{industry}'. One of: {', '.join(INDUSTRIES)}")
    if size not in COMPANY_SIZES:
        raise _fail(f"Unknown size '{size}'. One of: {', '.join(COMPANY_SIZES)}")
    if unknown := [h for h in has or [] if h not in VISITOR_HAS]:
        raise _fail(f"Unknown --has '{unknown[0]}'. One of: {', '.join(VISITOR_HAS)}")
    if language not in get_args(Lang):
        raise _fail("--language must be fi or en")
    if pain is not None and len(pain) > MAX_PAIN_POINT_CHARS:
        raise _fail(f"--pain is limited to {MAX_PAIN_POINT_CHARS} characters")
    if model is not None and get_model_info(model) is None:
        raise _fail(f"No pricing for model '{model}' (core/llm/pricing.py)")

    async def run(sm: async_sessionmaker[AsyncSession]) -> PipelineResult:
        async with sm() as s:
            tenant_id, config = await deps.load_tenant(s, slug)
        if config.assessment is None or not config.assessment.enabled:
            raise _fail(f"The assessment is not enabled for '{slug}' (assessment: in its config)")
        llm = deps.DEPS.make_llm(sm)
        assessment_id = uuid.uuid4()
        now = await deps.db_now(sm)
        async with sm() as s, s.begin():
            await repo.create_assessment(
                s,
                tenant_id,
                assessment_id=assessment_id,
                language=language,
                url=visitor_url,
                normalised_domain=site_domain(visitor_url),
                industry=industry,
                company_size=size,
                pain_point=pain,
                visitor_has=list(dict.fromkeys(has or [])),
                run_by_caller=True,
                # nobody gets a link to a CLI run: a hash of nothing anyone holds
                token_hash=hashlib.sha256(secrets.token_bytes(32)).hexdigest(),
                expires_at=now + repo.LOCKED_RETENTION,
            )
        async with deps.DEPS.make_visitor_client() as client:

            async def crawl(address: str, max_pages: int) -> SiteCrawl:
                return await crawl_site(
                    address,
                    client,
                    resolver=deps.DEPS.resolver,
                    delay=deps.DEPS.delay,
                    max_pages=max_pages,
                )

            return await run_assessment(
                sm,
                llm,
                tenant_id,
                config,
                assessment_id,
                crawl=crawl,
                model=model,
                use_cache=not no_cache,
            )

    result = run_with_sessionmaker(run)
    if as_json:
        stored = result.report or result.insufficient
        payload = {
            "status": result.status,
            "error_code": result.error_code,
            "cost_eur": result.cost_eur,
            "result": stored.model_dump(mode="json") if stored else None,
        }
        for text in json.dumps(payload, ensure_ascii=False, indent=2).splitlines():
            typer.echo(_printable(text))
    else:
        _print_result(result)
    if result.status == "failed":
        raise typer.Exit(code=1)


@app.command("send-emails")
def send_emails(slug: str = typer.Argument(..., help="Tenant slug")) -> None:
    """Send waiting report emails and due reminders (run hourly, with notify-pending)."""
    sender = deps.DEPS.make_sender()

    async def run(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s:
            tenant_id, cfg = await deps.load_tenant(s, slug)
        res = await send_pending_report_emails(sm, sender, tenant_id, cfg)
        typer.echo(f"Report emails: sent {res.sent}, failed {res.failed}, skipped {res.skipped}.")
        due = await send_due_reminders(sm, sender, tenant_id, cfg)
        typer.echo(f"Reminders: sent {due.sent}, failed {due.failed}, skipped {due.skipped}.")
        if res.failed or due.failed:
            raise typer.Exit(code=1)

    run_with_sessionmaker(run)
