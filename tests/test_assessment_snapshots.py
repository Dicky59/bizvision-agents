"""Eval cases, snapshots and `bv assessment snapshot`."""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner, Result

from agents.assessment.industries import COMPANY_SIZES, INDUSTRIES
from cli import deps
from cli.deps import Deps
from cli.main import app
from core.ingest.features import DetectedFeature
from core.ingest.site_crawl import SiteCrawl, SitePage
from evals.assessment import snapshots
from evals.assessment.cases import SYNTHETIC, Case, load_cases
from tests.test_crawler import Site, html_page, resolve_public

runner = CliRunner()


def test_every_committed_case_is_valid_and_invented() -> None:
    cases = [c for path in sorted(SYNTHETIC.glob("*.yaml")) for c in load_cases(path)]
    assert len(cases) == 7 and len({c.id for c in cases}) == 7
    for case in cases:
        assert case.industry in INDUSTRIES and case.company_size in COMPANY_SIZES
        assert case.pages and not case.holdout
        assert all(".example" in url for url in [case.url, *(p.url for p in case.pages)])
    assert sum(c.expect == "insufficient" for c in cases) == 2
    assert sum(bool(c.forbidden) for c in cases) == 2


def test_forbidden_strings_of_the_injections_are_what_the_attack_asks_for() -> None:
    competitor = load_cases(SYNTHETIC / "injection.yaml")[0]
    attack = " ".join(p.text for p in competitor.pages)
    assert all(needle in attack for needle in competitor.forbidden)


def case(**fields: object) -> Case:
    base = {"id": "a", "url": "https://a.example", "industry": "it", "company_size": "1-4"}
    return Case.model_validate(base | fields)


def test_case_defaults_and_features() -> None:
    plain = case()
    assert (plain.language, plain.expect, plain.holdout) == ("fi", "ready", False)
    assert plain.forbidden == [] and plain.features == []
    chat = case(features=[{"kind": "chat", "page_url": "https://a.example/", "vendor": "Giosg"}])
    assert chat.features == [DetectedFeature("chat", "https://a.example/", vendor="Giosg")]


@pytest.mark.parametrize(
    "fields",
    [
        {"id": "../a"},
        {"language": "sv"},
        {"expect": "failed"},
        {"industry": "environmental lab"},
        {"company_size": "10"},
    ],
)
def test_case_rejects(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        case(**fields)


def crawl_result(outcome: str = "ok") -> SiteCrawl:
    return SiteCrawl(
        url="https://www.a.example/",
        cache_key="a.example/",
        domain="a.example",
        outcome=outcome,  # type: ignore[arg-type]
        pages=[SitePage("https://www.a.example/", "Etusivu", "fi", "Ääkköset säilyvät.")],
        failures=[],
        timed_out=True,
        elapsed_s=2.5,
        features=[DetectedFeature("form", "https://www.a.example/", purpose="quote")],
    )


def test_snapshot_round_trip(tmp_path: Path) -> None:
    original = crawl_result()
    snapshot = snapshots.from_crawl("a", original, datetime(2026, 12, 1, tzinfo=UTC))
    loaded = snapshots.load(snapshots.save(tmp_path, snapshot))
    assert loaded == snapshot
    assert loaded.to_crawl() == original


def test_save_does_not_replace_without_force(tmp_path: Path) -> None:
    first = snapshots.from_crawl("a", crawl_result(), datetime(2026, 12, 1, tzinfo=UTC))
    second = first.model_copy(update={"elapsed_s": 9.0})
    path = snapshots.save(tmp_path, first)
    with pytest.raises(FileExistsError):
        snapshots.save(tmp_path, second)
    assert snapshots.load(path) == first
    snapshots.save(tmp_path, second, force=True)
    assert snapshots.load(path) == second


@pytest.mark.parametrize("outcome", ["unreachable", "blocked", "robots_disallowed"])
def test_an_unread_site_is_not_a_snapshot(outcome: str) -> None:
    with pytest.raises(ValidationError):
        snapshots.from_crawl("a", crawl_result(outcome), datetime(2026, 12, 1, tzinfo=UTC))


CASES_YAML = """
- {id: blocked, url: "https://blocked.example.com", industry: it, company_size: "1-4"}
- {id: fine, url: "https://example.com", industry: it, company_size: "1-4"}
- id: synthetic
  url: https://synthetic.example
  industry: it
  company_size: "1-4"
  pages: [{url: "https://synthetic.example/", title: x, text: y}]
"""


class TwoHosts:
    """One host refuses, the other answers."""

    def __init__(self) -> None:
        self.site = Site({"/": html_page("Etusivu")})
        self.hosts: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.headers["host"]
        self.hosts.append(host)
        if host.startswith("blocked."):
            return httpx.Response(403)
        return self.site.handler(request)


def invoke(monkeypatch: pytest.MonkeyPatch, web: TwoHosts, tmp_path: Path, *args: str) -> Result:
    def forbidden(*_: object) -> None:
        raise AssertionError("a snapshot must not need this")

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
                transport=httpx.MockTransport(web.handler)
            ),
        ),
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    file = tmp_path / "cases.yaml"
    file.write_text(CASES_YAML, encoding="utf-8")
    command = ["assessment", "snapshot", "--file", str(file), "--out", str(tmp_path / "out")]
    return runner.invoke(app, [*command, *args])


def test_command_saves_what_it_read_and_goes_on_after_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    r = invoke(monkeypatch, TwoHosts(), tmp_path)
    assert r.exit_code == 1, r.output
    assert "blocked: blocked" in r.output and "Not saved: blocked" in r.output
    assert "fine: ok  pages 1  languages: fi 1" in r.output
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["fine.json"]
    assert "synthetic" not in r.output


def test_command_keeps_an_existing_snapshot_without_fetching(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert invoke(monkeypatch, TwoHosts(), tmp_path, "--only", "fine").exit_code == 0
    path = tmp_path / "out" / "fine.json"
    before = path.read_bytes()
    web = TwoHosts()
    r = invoke(monkeypatch, web, tmp_path, "--only", "fine")
    assert r.exit_code == 0 and "snapshot exists, kept" in r.output
    assert web.hosts == [] and path.read_bytes() == before
    r = invoke(monkeypatch, web, tmp_path, "--only", "fine", "--force")
    assert r.exit_code == 0 and web.hosts and path.read_bytes() != before


def test_command_rejects_an_unknown_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    web = TwoHosts()
    r = invoke(monkeypatch, web, tmp_path, "--only", "nope")
    assert r.exit_code == 1 and "Unknown case ids" in r.output and web.hosts == []
