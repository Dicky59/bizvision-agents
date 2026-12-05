"""The assessment job worker: its own process, so that a deploy restarts the API in seconds while
this one finishes its running jobs. Same image, `uvicorn api.worker:app`.

It listens only on the compose network. `POST /kick` says that there is work; it carries nothing
and starting the worker looks for work anyway.
"""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response

from agents.assessment.jobs import JobRunner
from api.deps import in_process_runner
from core.config import get_settings


def create_worker_app(make_runner: Callable[[], JobRunner | None] = in_process_runner) -> FastAPI:
    logging.basicConfig(level=get_settings().log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        runner = make_runner()
        if runner is None:
            raise RuntimeError("the worker cannot run jobs: ANTHROPIC_API_KEY is not set")
        app.state.runner = runner
        runner.start()
        try:
            yield
        finally:
            await runner.stop()  # waits for running jobs

    app = FastAPI(
        title="bizvision-agents worker",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.post("/kick", status_code=204)
    async def kick() -> Response:
        app.state.runner.kick()
        return Response(status_code=204)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_worker_app()
