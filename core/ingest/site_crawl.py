"""A bounded, prioritised crawl of one company website that we do not know in advance.

Used for the assessment (phase 2): the URL comes from an anonymous visitor, so it must already
have passed `parse_visitor_url`, and the client should be
`make_client(allowed_ports=VISITOR_PORTS)`.
"""

import time
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import httpx

from core.ingest.crawler import (
    DEFAULT_DELAY,
    CrawledPage,
    CrawlFailure,
    CrawlOptions,
    CrawlReport,
    crawl,
    normalize_url,
    url_key,
)
from core.ingest.features import DetectedFeature, merge
from core.ingest.language import is_confident
from core.ingest.safety import Resolver, system_resolver
from core.ingest.selection import PageSelector
from core.tenants.config import IngestConfig

SITE_MAX_PAGES = 10
SITE_EXTRA_ATTEMPTS = 5  # fetches beyond the page limit, to refill lost slots
SITE_DEADLINE_S = 25.0
SITE_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SITE_MAX_SITEMAPS = 5
SITE_MAX_PAGE_CHARS = 8000
SITE_MAX_ARTICLE_CHARS = 2000  # a sample: an article says little about the company
SITE_MIN_CACHEABLE_PARTIAL = 5  # pages; fewer from a cut-off crawl are not worth keeping
_MIN_CONFIDENT_PAGES = 3  # before they may correct the others' language

Outcome = Literal["ok", "unreachable", "blocked", "robots_disallowed", "no_content"]

# Hosts where unrelated parties live under different paths. Only the submitted page is read:
# the host's front page, sitemap and other paths belong to somebody else.
SHARED_HOSTS = (
    "facebook.com",
    "instagram.com",
    "linkedin.com",
    "x.com",
    "twitter.com",
    "youtube.com",
    "tiktok.com",
    "google.com",
    "github.com",
    "medium.com",
    "linktr.ee",
)

_BLOCKED_STATUSES = frozenset({401, 403, 429})


def _without_www(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def site_domain(url: str) -> str:
    return _without_www((urlsplit(url).hostname or "").lower())


def is_shared_host(url: str) -> bool:
    domain = site_domain(url)
    return any(domain == h or domain.endswith(f".{h}") for h in SHARED_HOSTS)


def cache_key(url: str) -> str:
    """Host without `www.` plus path (and query). Never the domain alone: unrelated companies
    share domains (facebook.com/a, facebook.com/b)."""
    parts = urlsplit(normalize_url(url))
    netloc = _without_www(parts.netloc)
    return f"{netloc}{parts.path}" + (f"?{parts.query}" if parts.query else "")


def start_urls_for(url: str) -> list[str]:
    """The homepage, plus the submitted page if it is deeper (not on shared hosts)."""
    submitted = normalize_url(url)
    if is_shared_host(submitted):
        return [submitted]
    parts = urlsplit(submitted)
    home = urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
    return list(dict.fromkeys([home, submitted]))


@dataclass(frozen=True)
class SitePage:
    url: str
    title: str
    language: str | None
    text: str


@dataclass(frozen=True)
class SiteCrawl:
    url: str  # the normalised submitted URL
    cache_key: str
    domain: str
    outcome: Outcome
    pages: list[SitePage]  # front page / submitted page first, then by usefulness
    failures: list[CrawlFailure]
    timed_out: bool
    elapsed_s: float
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (url, reason)
    features: list[DetectedFeature] = field(default_factory=list)  # from every fetched page

    @property
    def cacheable(self) -> bool:
        """A failed or empty crawl must not be reused for a week, nor one the deadline cut off
        before it had read enough. A slow site would otherwise never be cached."""
        enough = len(self.pages) >= SITE_MIN_CACHEABLE_PARTIAL
        return self.outcome == "ok" and (not self.timed_out or enough)


def _outcome(pages: list[SitePage], failures: list[CrawlFailure], report: CrawlReport) -> Outcome:
    """Only `no_content` says something about the site's content; the rest mean we could not
    read it, and the visitor must not be told their site is empty."""
    if pages:
        return "ok"
    if report.ok_responses or any(f.kind == "no_content" for f in failures):
        return "no_content"
    if report.robots_blocked:
        return "robots_disallowed"
    if any(f.status in _BLOCKED_STATUSES for f in failures):
        return "blocked"
    return "unreachable"


def _settle_languages(pages: list[SitePage]) -> list[SitePage]:
    """A short page's language is a guess (often a wrong `lang` attribute taken on trust): it
    gets the language of the site's clear pages, if there are enough of them."""
    clear = [is_confident(p.text, p.language) for p in pages]
    votes = Counter(p.language for p, sure in zip(pages, clear, strict=True) if sure)
    if votes.total() < _MIN_CONFIDENT_PAGES:
        return pages
    language, count = votes.most_common(1)[0]
    if count * 2 <= votes.total():
        return pages
    return [
        p if sure else replace(p, language=language) for p, sure in zip(pages, clear, strict=True)
    ]


async def crawl_site(
    url: str,
    client: httpx.AsyncClient,
    *,
    resolver: Resolver = system_resolver,
    delay: float = DEFAULT_DELAY,
    max_pages: int = SITE_MAX_PAGES,
    deadline_s: float = SITE_DEADLINE_S,
) -> SiteCrawl:
    submitted = normalize_url(url)
    shared = is_shared_host(submitted)
    page_limit = 1 if shared else max_pages
    config = IngestConfig(
        start_urls=start_urls_for(submitted),
        use_sitemap=not shared,
        max_pages=page_limit,
    )
    selector = PageSelector(submitted)
    options = CrawlOptions(
        deadline_s=deadline_s,
        max_response_bytes=SITE_MAX_RESPONSE_BYTES,
        max_sitemaps=SITE_MAX_SITEMAPS,
        skip_pdfs=True,
        selector=selector,
        max_attempts=page_limit if shared else page_limit + SITE_EXTRA_ATTEMPTS,
        links_with_sitemap=True,
        adopt_redirect=lambda target: not is_shared_host(target),
        dedupe_key=url_key,
    )
    report = CrawlReport()
    found: list[CrawledPage] = []
    failures: list[CrawlFailure] = []
    read: set[str] = set()  # keys of every address that gave us a page
    started = time.monotonic()
    async for item in crawl(
        config, client, resolver=resolver, delay=delay, report=report, options=options
    ):
        if isinstance(item, CrawledPage):
            found.append(item)
        elif isinstance(item, CrawlFailure):
            failures.append(item)
    skipped = report.skipped
    if not found:
        # Better a thin page than telling a tiny site we could not read it: whether there is
        # enough to go on is decided later, from the text.
        found = [page for page, reason in skipped if reason != "duplicate"][:page_limit]
        skipped = [(page, reason) for page, reason in skipped if page not in found]
    for page in [*found, *(page for page, _ in skipped)]:
        read.update(url_key(u) for u in (page.url, page.fetched_url, page.requested_url))
    # A start page stays first even if it redirected to an address that ranks low
    # (a front page that lives at /henkiloasiakkaat).
    found.sort(key=lambda p: (p.is_start, selector.priority(p.url)), reverse=True)
    pages = [
        SitePage(
            p.url,
            p.title,
            p.language,
            p.text[: SITE_MAX_ARTICLE_CHARS if selector.is_article(p) else SITE_MAX_PAGE_CHARS],
        )
        for p in found
    ]
    pages = _settle_languages(pages)
    # another form of a page we did read may have failed: that page is not missing
    failures = [f for f in failures if url_key(f.url) not in read]
    return SiteCrawl(
        url=submitted,
        cache_key=cache_key(submitted),
        domain=site_domain(submitted),
        outcome=_outcome(pages, failures, report),
        pages=pages,
        failures=failures,
        timed_out=report.timed_out,
        elapsed_s=time.monotonic() - started,
        features=merge(report.features),
        # for a duplicate, the address that was fetched says more than the page it turned into
        skipped=[
            (page.requested_url if reason == "duplicate" else page.url, reason)
            for page, reason in skipped
        ],
    )
