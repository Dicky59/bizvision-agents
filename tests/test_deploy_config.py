"""Guards for the production deployment files (client-IP layering, docs off, secrets out of git)."""

import re
from pathlib import Path

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from agents.assessment.jobs import DRAIN_S
from api.main import create_app
from api.ratelimit import client_ip
from core.config import get_settings

ROOT = Path(__file__).resolve().parent.parent


def _request(peer: str, xff: str | None) -> Request:
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    return Request({"type": "http", "headers": headers, "client": (peer, 1234)})


def test_spoofed_xff_cannot_choose_the_rate_limit_key() -> None:
    """Production layering: uvicorn does not rewrite the peer, the app takes the entry Caddy
    appended (rightmost). A client-supplied leftmost entry must never become the key."""
    caddy = "172.18.0.3"
    spoofed = "6.6.6.6, 7.7.7.7, 198.51.100.7"  # last entry is what Caddy wrote
    assert client_ip(_request(caddy, spoofed), 1) == "198.51.100.7"
    # Without a trusted proxy the header is ignored entirely, and the peer is Caddy's address.
    assert client_ip(_request(caddy, spoofed), 0) == caddy


def test_uvicorn_does_not_interpret_forwarded_headers() -> None:
    """Only one layer may interpret X-Forwarded-For: the app (TRUSTED_PROXY_COUNT).
    uvicorn defaults to --proxy-headers, so the image must switch it off explicitly."""
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = re.search(r"^CMD\s+(\[.*\])\s*$", dockerfile, re.MULTILINE)
    assert cmd is not None, "Dockerfile needs an exec-form CMD"
    assert '"--no-proxy-headers"' in cmd.group(1)
    assert "--proxy-headers" not in cmd.group(1).replace("--no-proxy-headers", "")
    assert "--workers" not in cmd.group(1), "the rate limiter is in-memory: one process only"


def test_caddy_is_the_only_proxy_in_front() -> None:
    """TRUSTED_PROXY_COUNT=1 assumes exactly one proxy. A CDN in front of Caddy (or a
    `trusted_proxies` setting) changes the count, so this test must be revisited with it."""
    caddyfile = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    directives = "\n".join(
        line for line in caddyfile.splitlines() if not line.strip().startswith("#")
    )
    assert "trusted_proxies" not in directives
    env = (ROOT / "deploy" / "env.production.example").read_text(encoding="utf-8")
    assert re.search(r"^TRUSTED_PROXY_COUNT=1$", env, re.MULTILINE)


def test_caddy_logs_no_client_addresses() -> None:
    """No access log, and Caddy's own error logs are stripped of the request and peer address."""
    lines = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8").splitlines()
    directives = [line.strip() for line in lines if not line.strip().startswith("#")]
    # The only `log` directive is the global filter; a bare `log` in a site enables access logs.
    assert [d for d in directives if d == "log" or d.startswith("log ")] == ["log default {"]
    for rule in (
        "request delete",
        "remote delete",
        "remote_ip delete",
        r"error regexp ->\S+ ->[redacted]",
    ):
        assert rule in directives, rule


def test_deploy_applies_caddyfile_changes() -> None:
    """The Caddyfile is a single-file bind mount: `up -d` alone keeps the old config running."""
    script = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    validate = script.index("caddy caddy validate --config /etc/caddy/Caddyfile")
    migrate = script.index("alembic upgrade head </dev/null")
    compare = script.index(
        "$C exec -T caddy cat /etc/caddy/Caddyfile </dev/null | cmp -s - deploy/Caddyfile"
    )
    recreate = script.index("$C up -d --force-recreate --no-deps caddy")
    assert validate < migrate < compare < recreate < script.index('echo "remote steps done"')


def test_deploy_checks_the_api_through_caddy_before_the_worker() -> None:
    """A healthy api container does not prove that caddy reaches it (2026-12-07: a 502 right
    after "healthy"). Visitors' path first, then the worker."""
    script = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    healthy = script.index('[ "${status:-}" = "healthy" ] ||')
    checked = script.index("via_caddy\n", healthy)
    worker = script.index("$C up -d --remove-orphans")
    assert healthy < checked < worker
    assert '--resolve "$PUBLIC_HOST:443:127.0.0.1"' in script


def test_remote_deploy_commands_cannot_eat_the_script() -> None:
    """The remote part of deploy.sh is fed to `bash -s` on stdin. `compose run` and `exec` attach
    stdin (also with -T), so without </dev/null it swallows the remaining steps and bash exits 0.
    The redirect belongs to the compose command itself: before any pipe on the line."""
    script = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    heredoc = re.search(r"<<'REMOTE'[^\n]*\n(.*?)^REMOTE$(.*)", script, re.DOTALL | re.MULTILINE)
    assert heredoc is not None
    remote, local = heredoc.groups()
    runs = [
        line
        for line in remote.splitlines()
        if re.search(r"(\$C|docker( compose)?) (run|exec) ", line)
    ]
    assert len(runs) >= 3, "expected the validate, migration and Caddyfile-compare steps"
    for line in runs:
        assert " -T " in line, line
        assert line.split("|")[0].rstrip().endswith("</dev/null"), line
    # A truncated remote run must fail locally: the marker is the last remote command.
    assert remote.rstrip().splitlines()[-1] == 'echo "remote steps done"'
    assert "grep -qxF 'remote steps done'" in local


def test_production_env_template_has_no_secrets() -> None:
    env = (ROOT / "deploy" / "env.production.example").read_text(encoding="utf-8")
    for line in env.splitlines():
        name, _, value = line.partition("=")
        if name in {
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "RESEND_API_KEY",
            "ADMIN_API_KEY",
        }:
            assert value == "", f"{name} must be empty in the template"
    assert "npg_" not in env  # Neon password prefix


async def test_docs_are_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENABLE_DOCS", raising=False)
    get_settings.cache_clear()
    try:
        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            for path in ("/docs", "/redoc", "/openapi.json"):
                assert (await c.get(path)).status_code == 404, path
    finally:
        get_settings.cache_clear()


async def test_docs_can_be_enabled_for_development(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_DOCS", "true")
    get_settings.cache_clear()
    try:
        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            assert (await c.get("/openapi.json")).status_code == 200
    finally:
        get_settings.cache_clear()


def _seconds(value: str) -> int:
    return int(value.removesuffix("s"))


def _services() -> dict:
    compose = (ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    return yaml.safe_load(compose)["services"]


def test_a_stop_leaves_time_for_requests_and_running_assessments() -> None:
    api, worker = _services()["api"], _services()["worker"]
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    requests = int(re.findall(r'"--timeout-graceful-shutdown", "(\d+)"', dockerfile)[0])
    assert requests < _seconds(api["stop_grace_period"]) <= 30
    command = worker["command"]
    drain = int(command[command.index("--timeout-graceful-shutdown") + 1]) + DRAIN_S
    assert _seconds(worker["stop_grace_period"]) > drain


def test_jobs_run_in_the_worker_which_nothing_outside_reaches() -> None:
    api, worker = _services()["api"], _services()["worker"]
    assert api["environment"]["ASSESSMENT_WORKER_URL"] == "http://worker:8001"
    assert worker["image"] == api["image"] and "api.worker:app" in worker["command"]
    assert "ports" not in worker and "8001" in worker["healthcheck"]["test"][-1]
    assert "worker" not in (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")


def test_deploy_replaces_the_api_before_it_waits_for_the_worker() -> None:
    deploy = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    commands = [line.strip() for line in deploy.splitlines() if line.strip().startswith("$C ")]
    ups = [c for c in commands if c.startswith("$C up")]
    assert ups[:2] == ["$C up -d --no-deps api", "$C up -d --remove-orphans"]
    assert not [c for c in commands if re.search(r"\s(-t|--timeout)[\s=]\d", c)]


def test_the_smoke_test_never_creates_or_unlocks_a_real_assessment() -> None:
    """Every create it sends is a honeypot or a refused URL; it never unlocks."""
    smoke = (ROOT / "scripts" / "smoke.sh").read_text(encoding="utf-8")
    creates = [line for line in smoke.splitlines() if '"${post[@]}"' in line]
    assert len(creates) == 2
    assert all(r"\"fax\":" in line or "127.0.0.1" in line for line in creates)
    assert "/unlock" not in smoke
