import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from api.cors import TenantCORSMiddleware, make_origin_check
from api.deps import ApiDeps
from api.errors import install_error_handlers
from api.routers import admin, assessment, assistant, leads, widget
from core.config import get_settings


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """The assessment job runner lives as long as the process; starting it recovers stale jobs."""
    runner = app.state.deps.job_runner()
    if runner is not None:
        runner.start()
    try:
        yield
    finally:
        if runner is not None:
            await runner.stop()


def create_app(deps: ApiDeps | None = None) -> FastAPI:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    docs = settings.enable_docs
    app = FastAPI(
        title="bizvision-agents",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.deps = deps or ApiDeps()
    install_error_handlers(app)
    app.add_middleware(
        TenantCORSMiddleware,
        origin_check=make_origin_check(lambda: app.state.deps.sessionmaker()),
    )
    app.include_router(widget.router)
    app.include_router(widget.script_router)
    app.include_router(assistant.router)
    app.include_router(leads.router)
    app.include_router(assessment.router)
    app.include_router(admin.router)

    # HEAD too: `curl -I` and many uptime monitors use it. Hidden from the schema, since one
    # handler listed under two methods gets a duplicate operation ID.
    @app.head("/healthz", include_in_schema=False)
    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
