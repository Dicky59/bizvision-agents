"""A bounded, prioritised crawl of one company website that we do not know in advance.

Used for the assessment (phase 2): the URL comes from an anonymous visitor, so it must already
have passed `parse_visitor_url`, and the client should be
`make_client(allowed_ports=VISITOR_PORTS)`.
"""

import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote, urlsplit, urlunsplit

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
from core.ingest.safety import Resolver, system_resolver
from core.tenants.config import IngestConfig

SITE_MAX_PAGES = 10
SITE_DEADLINE_S = 25.0
SITE_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SITE_MAX_SITEMAPS = 5
SITE_MAX_PAGE_CHARS = 8000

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
_DEPTH_PENALTY = 1.5  # per path segment after the first
_SECTION_SLUG_WORDS = 3
_ARTICLE_SLUG_FACTOR = 0.3

# (score, word prefixes), fi / en / sv
_WANTED: tuple[tuple[float, tuple[str, ...]], ...] = (
    (
        5.0,
        ("palvelu", "tuote", "tuotte", "ratkaisu", "service", "product", "solution")
        + ("tjanst", "tjänst", "produkt"),
    ),
    (
        4.0,
        ("yritys", "yrityks", "meist", "about", "company", "om-oss", "foretag", "företag"),
    ),
    (
        3.0,
        ("yhtey", "contact", "kontakt", "ajanvaraus", "varaa", "tarjous", "tarjouspyy")
        + ("booking", "quote", "offert"),
    ),
    (1.0, ("hinn", "pricing", "price", "referenss", "asiakkaa", "toimiala", "kohde")),
)
_UNWANTED_PREFIXES = (
    ("blog", "uutis", "uutinen", "news", "ajankohtais", "artikkel", "article", "nyhet")
    + ("tietosuoja", "privacy", "cookie", "eväste", "evaste", "integritet", "dataskydd")
    + ("kayttoehdot", "käyttöehdot", "toimitusehdot", "terms", "rekry", "career", "tyopaik")
    + ("työpaik", "avoimet", "lediga", "login", "kirjaudu", "ostoskori", "checkout")
    + ("wp-content", "wp-json", "category", "kategoria", "author")
)
_UNWANTED_WORDS = frozenset({"ura", "jobs", "tag", "tags", "page", "cart", "kassa", "feed"})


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


def page_priority(url: str) -> float:
    """Higher is more likely to say what the company does."""
    parts = urlsplit(url)
    segments = [s for s in unquote(parts.path).lower().split("/") if s]
    if not segments and not parts.query:
        return 100.0
    penalty = _DEPTH_PENALTY * max(0, len(segments) - 1) + (2.0 if parts.query else 0.0)
    best = 0.0
    for segment in segments:
        segment = segment.rsplit(".", 1)[0] or segment  # drop .html / .php
        tokens = segment.replace("_", "-").split("-")
        words = [segment, *tokens]
        if any(w in _UNWANTED_WORDS or w.startswith(_UNWANTED_PREFIXES) for w in words):
            return -10.0 - penalty
        # A section is named "palvelut" or "tietoa-meista". A long or numbered slug that mentions
        # a keyword is an article or a campaign.
        article = len(tokens) > _SECTION_SLUG_WORDS or any(t.isdigit() for t in tokens)
        factor = _ARTICLE_SLUG_FACTOR if article else 1.0
        for score, prefixes in _WANTED:
            if any(w.startswith(prefixes) for w in words):
                best = max(best, score * factor)
    return best - penalty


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

    @property
    def cacheable(self) -> bool:
        """A failed, empty or cut-off crawl must not be reused for a week."""
        return self.outcome == "ok" and not self.timed_out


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
    config = IngestConfig(
        start_urls=start_urls_for(submitted),
        use_sitemap=not shared,
        max_pages=1 if shared else max_pages,
    )
    options = CrawlOptions(
        deadline_s=deadline_s,
        max_response_bytes=SITE_MAX_RESPONSE_BYTES,
        max_sitemaps=SITE_MAX_SITEMAPS,
        skip_pdfs=True,
        priority=page_priority,
        links_with_sitemap=True,
        adopt_redirect=lambda target: not is_shared_host(target),
        dedupe_key=url_key,
    )
    report = CrawlReport()
    found: list[tuple[bool, SitePage]] = []  # (is a start page, page)
    failures: list[CrawlFailure] = []
    read: set[str] = set()  # keys of every address that gave us a page
    started = time.monotonic()
    async for item in crawl(
        config, client, resolver=resolver, delay=delay, report=report, options=options
    ):
        if isinstance(item, CrawledPage):
            page = SitePage(item.url, item.title, item.language, item.text[:SITE_MAX_PAGE_CHARS])
            found.append((item.is_start, page))
            read.update(url_key(u) for u in (item.url, item.fetched_url, item.requested_url))
        elif isinstance(item, CrawlFailure):
            failures.append(item)
    # A start page stays first even if it redirected to an address that ranks low
    # (a front page that lives at /henkiloasiakkaat).
    found.sort(key=lambda f: (f[0], page_priority(f[1].url)), reverse=True)
    pages = [page for _, page in found]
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
    )
