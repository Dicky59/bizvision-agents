"""`bv assessment crawl` (a dry run without database, tenant or API keys) and `run`."""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner, Result

from cli import deps
from cli.deps import Deps
from cli.main import app
from core.db.models import AssessmentCrawl, Tenant
from core.db.session import make_engine
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from core.tenants.repository import upsert_tenant
from tests.assessment_helpers import ScriptedStops, config, opportunities_json, profile_json
from tests.test_crawler import Site, html_page, resolve_public

runner = CliRunner()


def invoke(monkeypatch: pytest.MonkeyPatch, site: Site, *args: str) -> Result:
    def forbidden(*_: object) -> None:
        raise AssertionError("the dry run must not need this")

    monkeypatch.setattr(
        deps,
        "DEPS",
        Deps(
            make_embedder=forbidden,  # type: ignore[arg-type]
            make_client=forbidden,  # type: ignore[arg-type]
            resolver=resolve_public,
            delay=0,
            make_llm=forbidden,  # type: ignore[arg-type]
            make_sender=forbidden,  # type: ignore[arg-type]
            make_visitor_client=lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(site.handler)
            ),
        ),
    )
    # a database URL that cannot work: the command must never open it
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    return runner.invoke(app, ["assessment", "crawl", *args])


def test_prints_pages_in_priority_order(monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(
        {
            "/": html_page("Etusivu", links=("/blogi", "/kampanja", "/palvelut")),
            "/blogi": html_page("Blogi"),
            "/kampanja": html_page("Kampanja"),
            "/palvelut": html_page("Palvelut"),
        }
    )
    r = invoke(monkeypatch, site, "--url", "example.com")
    assert r.exit_code == 0, r.output
    assert "URL:       https://example.com/" in r.output
    assert "Cache key: example.com/" in r.output
    assert r.output.index("[2] https://example.com/palvelut") < r.output.index(
        "[3] https://example.com/kampanja"
    )
    assert "[skipped: listing] https://example.com/blogi" in r.output
    assert "title: Palvelut" in r.output and "language: fi" in r.output
    assert "Detected in the HTML (finding nothing proves nothing):\n  (nothing)" in r.output
    assert "Outcome: ok   pages: 3" in r.output and "Cacheable: yes" in r.output


def test_unreadable_site_exits_1_and_lists_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    r = invoke(monkeypatch, Site({"/": httpx.Response(403)}), "--url", "https://example.com")
    assert r.exit_code == 1
    assert "[failed] https://example.com/" in r.output and "HTTP 403" in r.output
    assert "Outcome: blocked" in r.output and "Cacheable: no" in r.output


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "localhost", "https://a:b@example.com"])
def test_visitor_url_rules_apply(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    site = Site({"/": html_page("x")})
    r = invoke(monkeypatch, site, "--url", url)
    assert r.exit_code == 1 and "URL not accepted" in r.output
    assert site.requests == []


def test_terminal_escapes_from_the_site_are_not_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    hostile = "<p>Palvelumme \x1b[2J\x1b]0;owned\x07 yrityksille.</p>"
    site = Site({"/": html_page("Etu\x9bsivu", extra=hostile)})
    r = invoke(monkeypatch, site, "--url", "example.com")
    assert r.exit_code == 0, r.output
    assert not {"\x1b", "\x07", "\x9b"} & set(r.output)


async def test_default_visitor_client_is_limited_to_web_ports() -> None:
    async with deps.DEPS.make_visitor_client() as client:
        transport = client._transport_for_url(httpx.URL("https://example.com/"))
    backend = transport._pool._network_backend  # type: ignore[attr-defined]
    assert backend._allowed_ports == frozenset({80, 443})


# ---------------------------------------------------------------- run


def in_database(url: str, action: Callable[[AsyncSession], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = make_engine(url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                await action(session)
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(main())


@pytest.fixture
def assessment_tenant(
    cli_env: None, migrated_db: None, test_database_url: str
) -> Iterator[tuple[str, str]]:
    """(tenant slug, site host); both removed afterwards."""
    slug = f"t-{uuid.uuid4().hex[:10]}"
    host = f"{uuid.uuid4().hex}.fi"

    async def create(session: AsyncSession) -> None:
        await upsert_tenant(session, config(slug))

    async def remove(session: AsyncSession) -> None:
        await session.execute(delete(Tenant).where(Tenant.slug == slug))
        await session.execute(
            delete(AssessmentCrawl).where(AssessmentCrawl.cache_key.startswith(host))
        )

    in_database(test_database_url, create)
    yield slug, host
    in_database(test_database_url, remove)


def use_fakes(monkeypatch: pytest.MonkeyPatch, host: str, provider: ScriptedStops) -> None:
    site = Site(
        {"/": html_page("Etusivu", links=("/palvelut",)), "/palvelut": html_page("Palvelut")},
        host=host,
    )
    monkeypatch.setattr(
        deps,
        "DEPS",
        Deps(
            make_embedder=None,  # type: ignore[arg-type]
            make_client=None,  # type: ignore[arg-type]
            resolver=resolve_public,
            delay=0,
            make_llm=lambda sm: LLMClient(provider, sm, BudgetGuard(sm), 0.92),
            make_visitor_client=lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(site.handler)
            ),
        ),
    )


def run_args(slug: str, host: str, *extra: str) -> list[str]:
    base = ["assessment", "run", slug, "--url", host]
    return [*base, "--industry", "construction", "--size", "1-4", *extra]


def test_run_prints_the_report_and_usage_shows_its_cost(
    monkeypatch: pytest.MonkeyPatch, assessment_tenant: tuple[str, str]
) -> None:
    slug, host = assessment_tenant
    base = f"https://{host}"
    capability = {
        "what": "Oma ohjelmisto\x1b[2J",
        "kind": "own_software",
        "used_by": "customers",
        "functions": ["Ajanvaraus"],
        "evidence_url": f"{base}/",
        "quote": "Tarjoamme tekoälyratkaisuja pienille",
    }
    provider = ScriptedStops(
        profile_json(base, existing_digital=[capability]), opportunities_json(base=base)
    )
    use_fakes(monkeypatch, host, provider)
    r = runner.invoke(app, run_args(slug, host))
    assert r.exit_code == 0, r.output
    assert "Already has" in r.output and "Oma ohjelmisto" in r.output and "\x1b" not in r.output
    assert "1. Mahdollisuus 1  [email_agent: email_agent fi]" in r.output
    assert f"Evidence: {base}/palvelut" in r.output
    assert "Status: ready   pages: 2   cost: EUR 0.0" in r.output
    usage = runner.invoke(app, ["usage", slug]).output
    assert "assessment_opportunities" in usage
    assert "Assessment: EUR 0.0129" in usage and "of EUR 15.00 budget" in usage


def test_run_json_and_failure_exit_code(
    monkeypatch: pytest.MonkeyPatch, assessment_tenant: tuple[str, str]
) -> None:
    slug, host = assessment_tenant
    use_fakes(monkeypatch, host, ScriptedStops(("", "refusal")))
    r = runner.invoke(app, run_args(slug, host, "--json", "--no-cache"))
    assert r.exit_code == 1, r.output
    payload = json.loads(r.output[r.output.index("{") :])
    assert payload["status"] == "failed" and payload["error_code"] == "llm_refused"
    assert payload["result"] is None


@pytest.mark.parametrize(
    ("option", "value", "message"),
    [
        ("--industry", "farming", "Unknown industry"),
        ("--size", "3", "Unknown size"),
        ("--language", "sv", "must be fi or en"),
        ("--pain", "x" * 501, "limited to 500"),
        ("--model", "claude-typo", "No pricing"),
        ("--url", "http://127.0.0.1", "URL not accepted"),
    ],
)
def test_run_rejects_bad_input_before_touching_the_database(
    monkeypatch: pytest.MonkeyPatch, option: str, value: str, message: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    r = runner.invoke(app, [*run_args("any", "example.com"), option, value])
    assert r.exit_code == 1 and message in r.output


# ---------------------------------------------------------------- bv evals assessment


def evals_args(slug: str, tmp_path: Path, *extra: str) -> list[str]:
    local = tmp_path / "cases.yaml"
    held = "id: held, url: 'https://held.test', industry: it, company_size: '1-4', holdout: true"
    local.write_text(f"- {{{held}}}\n", encoding="utf-8")
    base = ["evals", "assessment", slug, "--file", str(local), "--label", "one"]
    return [*base, "--snapshots", str(tmp_path / "snap"), "--out", str(tmp_path / "runs"), *extra]


def use_eval_llm(monkeypatch: pytest.MonkeyPatch, provider: ScriptedStops) -> None:
    def forbidden(*_: object) -> None:
        raise AssertionError("an eval run must not need this")

    monkeypatch.setattr(
        deps,
        "DEPS",
        Deps(
            make_embedder=forbidden,  # type: ignore[arg-type]
            make_client=forbidden,  # type: ignore[arg-type]
            resolver=resolve_public,
            delay=0,
            make_llm=forbidden,  # type: ignore[arg-type]
            make_eval_llm=lambda sm: LLMClient(provider, sm, BudgetGuard(sm), 0.92),
            make_visitor_client=forbidden,  # type: ignore[arg-type]
        ),
    )


def test_evals_refuse_a_named_holdout_case_before_spending(
    monkeypatch: pytest.MonkeyPatch, assessment_tenant: tuple[str, str], tmp_path: Path
) -> None:
    provider = ScriptedStops()
    use_eval_llm(monkeypatch, provider)
    r = runner.invoke(app, evals_args(assessment_tenant[0], tmp_path, "--only", "held"))
    assert r.exit_code == 1 and "--include-holdout" in r.output
    assert not provider.calls and not (tmp_path / "runs").exists()


def test_evals_print_an_estimate_write_the_run_and_keep_it(
    monkeypatch: pytest.MonkeyPatch, assessment_tenant: tuple[str, str], tmp_path: Path
) -> None:
    provider = ScriptedStops(profile_json(sufficient=False, existing_digital=[]))
    use_eval_llm(monkeypatch, provider)
    args = evals_args(assessment_tenant[0], tmp_path, "--only", "insufficient-parked-domain")
    r = runner.invoke(app, args)
    assert r.exit_code == 0, r.output
    assert "Estimated cost: EUR" in r.output and "Budget EUR 5.00" in r.output
    assert "Checks passed in 1 of 1 runs" in r.output
    assert (tmp_path / "runs" / "one" / "review.yaml").exists()
    again = runner.invoke(app, args)
    assert again.exit_code == 1 and "exists" in again.output and len(provider.calls) == 1


def test_the_snapshot_line_marks_possible_signals_and_lists_script_hosts() -> None:
    from cli.assessment import _snapshot_line
    from core.ingest.features import DetectedFeature
    from core.ingest.site_crawl import SiteCrawl

    crawl = SiteCrawl(
        url="https://a.test/",
        cache_key="k",
        domain="a.test",
        outcome="ok",
        pages=[],
        failures=[],
        timed_out=False,
        elapsed_s=1.0,
        features=[
            DetectedFeature(
                "chat", "https://a.test/", vendor="c.vendor.test", certainty="possible"
            ),
            DetectedFeature(
                "script", "https://a.test/", vendor="s.vendor.test", certainty="possible"
            ),
        ],
    )
    line = _snapshot_line("a", crawl)
    first = line.splitlines()[0]
    assert "chat c.vendor.test [possible]" in first and "s.vendor.test" not in first
    assert line.endswith("unrecognised third-party scripts: s.vendor.test")
