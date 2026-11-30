"""`bv assessment crawl`: a dry run without database, tenant or API keys."""

import httpx
import pytest
from typer.testing import CliRunner, Result

from cli import deps
from cli.deps import Deps
from cli.main import app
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
