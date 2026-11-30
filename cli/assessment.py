"""`bv assessment ...`: phase 2 tooling.

`crawl` is a dry run of what the assessment would read from a website: no database, no tenant,
no API keys. It applies the same URL rules and limits as a visitor-submitted URL.
"""

import asyncio
from typing import Annotated

import typer

from cli import deps
from cli.tenants import _fail
from core.ingest.crawler import preview
from core.ingest.errors import UnsafeUrl
from core.ingest.safety import parse_visitor_url
from core.ingest.site_crawl import SITE_MAX_PAGES, SiteCrawl, crawl_site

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
