"""The job runner starts and stops with the application."""

from api.deps import ApiDeps
from api.main import create_app, lifespan


class FakeRunner:
    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def kick(self) -> None:
        self.events.append("kick")

    async def stop(self) -> None:
        self.events.append("stop")


async def test_the_runner_lives_as_long_as_the_app() -> None:
    runner = FakeRunner()
    app = create_app(ApiDeps(job_runner=lambda: runner))
    async with lifespan(app):
        assert runner.events == ["start"]
    assert runner.events == ["start", "stop"]


async def test_the_app_starts_without_a_runner() -> None:
    async with lifespan(create_app(ApiDeps(job_runner=lambda: None))):
        pass
