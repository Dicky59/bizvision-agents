"""App wiring and request dependencies.

External collaborators are injectable (`ApiDeps`) so tests need no keys and no network.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import httpx
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agents.assessment.jobs import InProcessRunner, JobRunner
from agents.assistant.factory import make_chat_service
from agents.assistant.service import ChatService
from api.errors import ApiError, forbidden
from api.ratelimit import InMemoryLimiter, RateLimiter, client_ip, ip_key
from core.config import get_settings
from core.db.session import get_sessionmaker
from core.embeddings.client import EmbeddingClient
from core.embeddings.openai_provider import OpenAIEmbeddingProvider
from core.ingest.crawler import DEFAULT_DELAY, make_client
from core.ingest.safety import VISITOR_PORTS, Resolver, system_resolver
from core.ingest.site_crawl import SiteCrawl, crawl_site
from core.llm.anthropic_provider import AnthropicProvider
from core.llm.budget import BudgetGuard
from core.llm.client import LLMClient
from core.notify.sender import EmailSender, make_sender
from core.tenants.service import ResolvedTenant, resolve_public_tenant

log = logging.getLogger(__name__)

SessionMaker = async_sessionmaker[AsyncSession]

DEFAULT_WIDGET_DIST = Path(__file__).resolve().parent.parent / "widget" / "dist"

_chat_service: ChatService | None = None
_embedder: EmbeddingClient | None = None
_sender: EmailSender | None = None
_job_runner: JobRunner | None = None


def default_embedder() -> EmbeddingClient:
    global _embedder
    if _embedder is None:
        s = get_settings()
        if not s.openai_api_key:
            log.error("embeddings unavailable: OPENAI_API_KEY not set")
            raise ApiError(503, "unavailable")
        _embedder = EmbeddingClient(
            OpenAIEmbeddingProvider(s.openai_api_key), get_sessionmaker(), s.eur_per_usd
        )
    return _embedder


def default_chat_service() -> ChatService:
    global _chat_service
    if _chat_service is None:
        s = get_settings()
        if not s.anthropic_api_key:
            log.error("chat unavailable: ANTHROPIC_API_KEY not set")
            raise ApiError(503, "unavailable")
        sm = get_sessionmaker()
        llm = LLMClient(AnthropicProvider(s.anthropic_api_key), sm, BudgetGuard(sm), s.eur_per_usd)
        _chat_service = make_chat_service(llm, default_embedder(), sm)
    return _chat_service


def default_sender() -> EmailSender:
    global _sender
    if _sender is None:
        s = get_settings()
        _sender = make_sender(s.resend_api_key, s.email_from)
    return _sender


async def _visitor_crawl(url: str, max_pages: int) -> SiteCrawl:
    # typed by a stranger: ports 80/443 only, on top of the address pinning
    async with make_client(allowed_ports=VISITOR_PORTS) as client:
        return await crawl_site(url, client, max_pages=max_pages)


class RemoteRunner:
    """The API's side of a separate worker (`api.worker`): it only says that there is work. A lost
    kick costs a delay, not a job: the worker looks when it starts, and a visitor's next status
    poll kicks again."""

    def __init__(self, url: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._url = f"{url.rstrip('/')}/kick"
        self._transport = transport
        self.pending: set[asyncio.Task[None]] = set()

    def start(self) -> None: ...

    def kick(self) -> None:
        if self.pending:  # one on its way is enough
            return
        task = asyncio.create_task(self._send())
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _send(self) -> None:
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=3, trust_env=False
            ) as client:
                (await client.post(self._url)).raise_for_status()
        except httpx.HTTPError as e:
            log.warning("assessment worker not reached: %s", type(e).__name__)

    async def stop(self) -> None:
        await asyncio.gather(*self.pending, return_exceptions=True)


def in_process_runner() -> JobRunner | None:
    """None without an Anthropic key: its jobs could only fail."""
    s = get_settings()
    if not s.anthropic_api_key:
        log.warning("assessment jobs are off: ANTHROPIC_API_KEY not set")
        return None
    sm = get_sessionmaker()
    llm = LLMClient(AnthropicProvider(s.anthropic_api_key), sm, BudgetGuard(sm), s.eur_per_usd)
    return InProcessRunner(sm, lambda: llm, _visitor_crawl)


def default_job_runner() -> JobRunner | None:
    """One per process: the worker's kicker if there is a worker, else the runner itself."""
    global _job_runner
    if _job_runner is None:
        url = get_settings().assessment_worker_url
        _job_runner = RemoteRunner(url) if url else in_process_runner()
    return _job_runner


def _proxy_count() -> int:
    return get_settings().trusted_proxy_count


def _admin_key() -> str:
    return get_settings().admin_api_key


@dataclass
class ApiDeps:
    sessionmaker: Callable[[], SessionMaker] = get_sessionmaker
    chat_service: Callable[[], ChatService] = default_chat_service
    sender: Callable[[], EmailSender] = default_sender
    job_runner: Callable[[], JobRunner | None] = default_job_runner
    limiter: RateLimiter = field(default_factory=InMemoryLimiter)
    trusted_proxy_count: Callable[[], int] = _proxy_count
    notify_backoff: tuple[float, ...] = (1.0, 4.0)  # delays between email send attempts
    admin_key: Callable[[], str] = _admin_key
    embedder: Callable[[], EmbeddingClient] = default_embedder
    crawl_client: Callable[[], httpx.AsyncClient] = make_client
    resolver: Resolver = system_resolver
    crawl_delay: float = DEFAULT_DELAY
    widget_dist: Path = DEFAULT_WIDGET_DIST  # where `npm run build` puts widget.js


def get_deps(request: Request) -> ApiDeps:
    return request.app.state.deps


Deps = Annotated[ApiDeps, Depends(get_deps)]


async def get_session(deps: Deps) -> AsyncIterator[AsyncSession]:
    async with deps.sessionmaker()() as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]


async def public_tenant(slug: str, request: Request, session: Session) -> ResolvedTenant:
    tenant = await resolve_public_tenant(session, slug, request.headers.get("origin"))
    if tenant is None:
        raise forbidden()
    return tenant


PublicTenant = Annotated[ResolvedTenant, Depends(public_tenant)]


def ip_of(request: Request, deps: ApiDeps) -> str:
    """The client, for rate-limit keys: a keyed hash, never the address itself (ADR-017)."""
    return ip_key(client_ip(request, deps.trusted_proxy_count()))
