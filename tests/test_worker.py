"""The separate job worker, and how the API tells it that there is work."""

import asyncio
import logging

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from api import deps
from api.worker import create_worker_app
from core.config import get_settings
from tests.test_api_lifespan import FakeRunner


async def test_the_worker_runs_the_runner_and_takes_kicks() -> None:
    runner = FakeRunner()
    app = create_worker_app(lambda: runner)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://w") as c:
            assert (await c.post("/kick")).status_code == 204
            assert (await c.get("/healthz")).json() == {"status": "ok"}
    assert runner.events == ["start", "kick", "stop"]


async def test_a_worker_that_cannot_run_jobs_does_not_start() -> None:
    app = create_worker_app(lambda: None)
    with pytest.raises(RuntimeError):
        async with app.router.lifespan_context(app):
            pass


async def test_a_kick_reaches_the_worker_and_a_dead_worker_is_only_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[str] = []
    down = False

    def handler(request: httpx.Request) -> httpx.Response:
        if down:
            raise httpx.ConnectError("no worker")
        seen.append(f"{request.method} {request.url}")
        return httpx.Response(204)

    kicker = deps.RemoteRunner("http://worker:8001/", transport=httpx.MockTransport(handler))
    kicker.start()
    kicker.kick()
    await asyncio.gather(*kicker.pending)
    assert seen == ["POST http://worker:8001/kick"]
    down = True
    with caplog.at_level(logging.WARNING):
        kicker.kick()
        await asyncio.gather(*kicker.pending)
    assert "ConnectError" in caplog.text
    await kicker.stop()


def test_with_a_worker_url_the_api_runs_no_jobs_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "_job_runner", None)
    monkeypatch.setattr(get_settings(), "assessment_worker_url", "http://worker:8001")
    assert isinstance(deps.default_job_runner(), deps.RemoteRunner)
