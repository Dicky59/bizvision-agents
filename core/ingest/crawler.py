"""Polite, SSRF-safe website crawler: robots.txt, sitemap-first with BFS fallback, trafilatura.

All network access goes through `core.ingest.safety.safe_get`. The httpx client is injected
(tests pass a MockTransport) and must not follow redirects itself.
"""

import asyncio
import hashlib
import json
import logging
import re
import warnings
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from http.cookiejar import DefaultCookiePolicy
from typing import Literal, Protocol
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from lxml import html as lxml_html

from core.ingest.errors import FetchError, IngestError, UnsafeUrl
from core.ingest.features import DetectedFeature, detect
from core.ingest.language import detect_language
from core.ingest.pinned import PinnedTransport
from core.ingest.safety import MAX_RESPONSE_BYTES, Resolver, safe_get, system_resolver
from core.tenants.config import IngestConfig

with warnings.catch_warnings():
    # trafilatura imports urllib3's SOCKS support, which warns that PySocks is not installed.
    # We never use that downloader (and PySocks would make it read proxy variables).
    warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
    import trafilatura

log = logging.getLogger(__name__)

USER_AGENT = "BizVisionBot/1.0 (+https://bizvision.fi/bot)"
REQUEST_TIMEOUT = 15.0
CONCURRENCY = 4
DEFAULT_DELAY = 0.5
MAX_SITEMAPS = 20
MAX_SITEMAP_DEPTH = 3
SITEMAP_DEADLINE_SHARE = 0.3  # of an overall deadline: sitemaps must not use it all up
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class CrawledPage:
    url: str  # normalised identity (canonical when same-domain)
    fetched_url: str
    title: str
    text: str
    language: str | None
    content_hash: str
    is_start: bool = False  # reached through one of the configured start URLs
    requested_url: str = ""  # the address as it was queued
    nav_labels: frozenset[str] = frozenset()  # link texts of the page's navigation, casefolded
    schema_types: frozenset[str] = frozenset()  # JSON-LD @type values


@dataclass(frozen=True)
class CrawledPdf:
    url: str
    data: bytes


@dataclass(frozen=True)
class CrawlFailure:
    url: str
    reason: str
    kind: Literal["network", "http", "unsafe", "no_content"] = "network"
    status: int | None = None  # set for kind="http"


CrawlItem = CrawledPage | CrawledPdf | CrawlFailure


@dataclass
class CrawlReport:
    """Filled in by `crawl`. `truncated`: it stopped with URLs left (max_pages or deadline).
    `timed_out`: the deadline cut off sitemap discovery or page fetches."""

    attempted: int = 0
    truncated: bool = False
    timed_out: bool = False
    robots_blocked: int = 0
    ok_responses: int = 0
    # pages a selector turned down, with the reason ("duplicate" for a second copy of a page)
    skipped: list[tuple[CrawledPage, str]] = field(default_factory=list)
    # forms and widgets of every page that was parsed, whether or not the page was kept
    features: list[DetectedFeature] = field(default_factory=list)


class Selector(Protocol):
    """Chooses pages in a crawl with few slots (see `core.ingest.selection`)."""

    def observe(self, url: str, final_url: str, page: "PageData", *, is_start: bool) -> None: ...
    # after the start pages, with the addresses waiting: from then on `in_scope` is applied
    def end_start_phase(self, queued: list[str]) -> None: ...
    def in_scope(self, url: str) -> bool: ...
    def priority(self, url: str) -> float: ...  # higher is fetched earlier
    def reject(self, page: CrawledPage) -> str | None: ...
    # a fetch that turned out to be a page already read; may narrow `in_scope`
    def duplicate(self, page: CrawledPage) -> None: ...


@dataclass(frozen=True)
class CrawlOptions:
    """Extra limits and behaviour for crawls of sites we do not know (see `site_crawl`).
    The defaults leave tenant ingestion as it was."""

    deadline_s: float | None = None  # whole crawl; pages fetched by then are kept
    max_response_bytes: int = MAX_RESPONSE_BYTES
    max_sitemaps: int = MAX_SITEMAPS
    skip_pdfs: bool = False
    selector: Selector | None = None
    # If set: `max_pages` limits the pages yielded and this limits the fetches, so a page that
    # fails or is rejected does not use up a slot. If not, `max_pages` limits the fetches.
    max_attempts: int | None = None
    links_with_sitemap: bool = False  # follow page links even when a sitemap was found
    # If set: pages that redirect off the site are dropped, except start URLs, whose content is
    # kept. The predicate says whether to go on crawling a start URL's redirect target.
    adopt_redirect: Callable[[str], bool] | None = None
    # If set: URLs with the same key are one page (see `url_key`). It is used for comparison only;
    # requests keep the address as it was linked.
    dedupe_key: Callable[[str], str] | None = None


def make_client(*, allowed_ports: frozenset[int] | None = None) -> httpx.AsyncClient:
    """Client for the crawler: connects only to validated addresses (never through a proxy from
    the environment) and follows no redirects itself (safe_get validates each hop)."""
    return httpx.AsyncClient(
        transport=PinnedTransport(allowed_ports=allowed_ports),
        timeout=REQUEST_TIMEOUT,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": USER_AGENT},
    )


# ---------------------------------------------------------------- URL helpers


def normalize_url(url: str) -> str:
    """Lowercase scheme/host, drop default port and fragment, strip trailing slash (not on root)."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    netloc = host if port is None or _DEFAULT_PORTS.get(scheme) == port else f"{host}:{port}"
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


# hsLang & co: added to internal links by HubSpot, the page is the same
_TRACKING_PARAMS = frozenset({"gclid", "fbclid", "msclkid", "hslang", "_hsenc", "_hsmi"})


def url_key(url: str) -> str:
    """Comparison key for "is this the same page": ignores the scheme, `www.`, tracking
    parameters, percent-encoding differences and a trailing slash."""
    parts = urlsplit(normalize_url(url))
    netloc = parts.netloc[4:] if parts.netloc.startswith("www.") else parts.netloc
    path = quote(unquote(parts.path), safe="/:@!$&'()*+,;=")
    query = urlencode(
        [
            (name, value)
            for name, value in parse_qsl(parts.query, keep_blank_values=True)
            if not name.lower().startswith("utm_") and name.lower() not in _TRACKING_PARAMS
        ]
    )
    return f"{netloc}{path}" + (f"?{query}" if query else "")


def _site(host: str | None) -> str:
    h = (host or "").lower()
    return h[4:] if h.startswith("www.") else h


def same_domain(a: str, b: str) -> bool:
    """Same site, treating www.example.com and example.com as one."""
    return _site(urlsplit(a).hostname) == _site(urlsplit(b).hostname)


def _is_pdf_url(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf")


_ASSET_SUFFIXES = tuple(
    ".jpg .jpeg .png .gif .webp .avif .svg .ico .bmp .tif .tiff .mp3 .mp4 .mov .webm .zip .gz "
    ".doc .docx .xls .xlsx .ppt .pptx .odt .css .js .json .woff .woff2 .ics .vcf".split()
)


def _is_asset_url(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(_ASSET_SUFFIXES)


def _looks_like_pdf(link: str) -> bool:
    try:
        return _is_pdf_url(link)
    except ValueError:
        return False


def _join(base: str, href: str) -> str | None:
    try:
        return urljoin(base, href)
    except ValueError:  # e.g. an unbalanced IPv6 bracket
        return None


def _allowed_by_patterns(url: str, include: list[str], exclude: list[str]) -> bool:
    if any(p in url for p in exclude):
        return False
    return not include or any(p in url for p in include)


# ---------------------------------------------------------------- parsing helpers


def parse_sitemap(xml_bytes: bytes) -> tuple[list[str], list[str]]:
    """Return (page_urls, child_sitemap_urls). Rejects DTDs/entities (XML bombs)."""
    head = xml_bytes[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in xml_bytes[:65536].lower():
        raise FetchError("sitemap contains a DTD/entity declaration")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise FetchError(f"invalid sitemap XML: {e}") from e
    tag = root.tag.rsplit("}", 1)[-1]
    locs = [
        (el.text or "").strip()
        for el in root.iter()
        if el.tag.rsplit("}", 1)[-1] == "loc" and (el.text or "").strip()
    ]
    return ([], locs) if tag == "sitemapindex" else (locs, [])


@dataclass(frozen=True)
class PageData:
    title: str
    text: str
    language: str | None
    canonical: str | None
    links: list[str]
    nav_links: tuple[str, ...] = ()
    nav_labels: frozenset[str] = frozenset()
    schema_types: frozenset[str] = frozenset()
    alternates: tuple[tuple[str, str], ...] = ()  # (hreflang, address of that language version)
    features: tuple[DetectedFeature, ...] = ()


# links in a menu: <nav>, <header> or role=navigation, but not the footer's
_NAV_ANCHORS = (
    "//a[@href][ancestor::nav or ancestor::header or ancestor::*[@role='navigation']]"
    "[not(ancestor::footer)]"
)


def _schema_types(tree: lxml_html.HtmlElement) -> frozenset[str]:
    found: set[str] = set()
    for script in tree.xpath("//script[@type='application/ld+json']/text()"):
        try:
            pending: list[object] = [json.loads(script)]
        except (ValueError, RecursionError):
            continue
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
            elif isinstance(node, dict):
                kind = node.get("@type")
                found.update(
                    k for k in (kind if isinstance(kind, list) else [kind]) if isinstance(k, str)
                )
                pending.extend(node.values())
    return frozenset(found)


def extract_page(html_text: str, page_url: str) -> PageData | None:
    """Pure/sync extraction (run in a thread): main content as markdown + links/canonical."""
    text = trafilatura.extract(
        html_text,
        url=page_url,
        favor_recall=True,
        include_formatting=True,
        include_tables=True,
        include_links=False,
        output_format="markdown",
    )
    try:
        tree = lxml_html.fromstring(html_text)
    except (ValueError, lxml_html.etree.ParserError):
        return None
    lang_attr = (tree.get("lang") or tree.get("xml:lang") or "").strip() or None
    alternates = tuple(
        (link.get("hreflang").strip().lower(), url)
        for link in tree.xpath("//link[@href][@hreflang]")
        if (url := _join(page_url, link.get("href"))) is not None
    )
    canonical = None
    for link in tree.xpath("//link[@href]"):
        if "canonical" in (link.get("rel") or "").lower().split():
            canonical = _join(page_url, link.get("href"))
            break
    links = [u for h in tree.xpath("//a/@href") if (u := _join(page_url, h)) is not None]
    anchors = tree.xpath(_NAV_ANCHORS)
    joined = (_join(page_url, a.get("href")) for a in anchors)
    nav_links = tuple(u for u in joined if u is not None)
    nav_labels = frozenset(
        label for a in anchors if (label := " ".join(a.text_content().split()).casefold())
    )
    schema_types = _schema_types(tree)
    title = ""
    meta = trafilatura.extract_metadata(html_text)
    if meta is not None and meta.title:
        title = meta.title.strip()
    if not title:
        t = tree.xpath("//title/text()")
        title = t[0].strip() if t else ""
    cleaned = (text or "").strip()
    language = detect_language(cleaned, lang_attr) if cleaned else None
    features = detect(tree, page_url, title)
    return PageData(
        title,
        cleaned,
        language,
        canonical,
        links,
        nav_links,
        nav_labels,
        schema_types,
        alternates,
        features,
    )


# ---------------------------------------------------------------- crawler


class _Robots:
    def __init__(self) -> None:
        self._parser: RobotFileParser | None = None
        self.sitemaps: list[str] = []
        self.error: str | None = None  # network failure: nothing may be fetched (RFC 9309)
        self._disallow_all = False

    def load(self, status: int, body: bytes) -> None:
        if status >= 500:  # RFC 9309: unreachable robots.txt -> assume disallow
            self._disallow_all = True
            return
        if status >= 400:
            return  # no robots.txt -> everything allowed
        rp = RobotFileParser()
        rp.parse(body.decode("utf-8", errors="replace").splitlines())
        self._parser = rp
        self.sitemaps = list(rp.site_maps() or [])

    def allowed(self, url: str) -> bool:
        if self._disallow_all:
            return False
        return self._parser is None or self._parser.can_fetch(USER_AGENT, url)


async def crawl(
    config: IngestConfig,
    client: httpx.AsyncClient,
    *,
    resolver: Resolver = system_resolver,
    delay: float = DEFAULT_DELAY,
    concurrency: int = CONCURRENCY,
    report: CrawlReport | None = None,
    options: CrawlOptions | None = None,
) -> AsyncIterator[CrawlItem]:
    """Crawl per tenant ingest config, yielding pages, PDFs (raw bytes) and failures."""
    opts = options or CrawlOptions()
    stats = report if report is not None else CrawlReport()
    start_urls = [normalize_url(u) for u in config.start_urls]
    if not start_urls:
        return
    # Stateless crawling: sites with sticky locale cookies (e.g. after visiting /fi/...) would
    # otherwise serve a different language for later pages. Blocks all cookies on this client.
    client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    headers = {"User-Agent": USER_AGENT}
    robots: dict[str, _Robots] = {}
    robots_locks: dict[str, asyncio.Lock] = {}
    sites = list(start_urls)  # grows if a start URL's redirect target is adopted
    loop = asyncio.get_running_loop()
    deadline = None if opts.deadline_s is None else loop.time() + opts.deadline_s

    def remaining() -> float | None:
        return None if deadline is None else max(0.0, deadline - loop.time())

    async def fetch(url: str) -> tuple[httpx.Response, bytes]:
        return await safe_get(
            client, url, resolver=resolver, max_bytes=opts.max_response_bytes, headers=headers
        )

    async def robots_for(url: str) -> _Robots:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        async with robots_locks.setdefault(origin, asyncio.Lock()):
            if origin not in robots:
                rules = _Robots()
                try:
                    resp, body = await fetch(f"{origin}/robots.txt")
                    rules.load(resp.status_code, body)
                except IngestError as e:
                    log.info("robots.txt unavailable for %s: %s", origin, e)
                except (httpx.HTTPError, httpx.InvalidURL) as e:
                    log.info("robots.txt unreachable for %s: %s", origin, type(e).__name__)
                    rules.error = type(e).__name__
                # cached only once loaded: nobody may see a half-built "everything allowed"
                robots[origin] = rules
        return robots[origin]

    def wanted(url: str) -> bool:
        if urlsplit(url).scheme not in ("http", "https"):
            return False
        if not any(same_domain(url, s) for s in sites):
            return False
        if opts.skip_pdfs and _is_pdf_url(url):
            return False
        if opts.selector is not None and _is_asset_url(url):
            return False  # image links would use up fetches
        return _allowed_by_patterns(url, config.include_patterns, config.exclude_patterns)

    async def fetch_xml(url: str) -> bytes | None:
        try:
            resp, body = await fetch(url)
        except (IngestError, httpx.HTTPError, httpx.InvalidURL) as e:
            log.info("sitemap fetch failed for %s: %s", url, e)
            return None
        return body if resp.status_code == 200 else None

    async def discover_sitemap_urls(pages: list[str]) -> None:
        """Appends to `pages` as it goes, so a timeout keeps what was already found."""
        candidates: list[str] = []
        adopted = sites[len(start_urls) :]
        for s in [*adopted, *start_urls]:
            parts = urlsplit(s)
            origin = f"{parts.scheme}://{parts.netloc}"
            candidates.extend((await robots_for(s)).sitemaps)
            candidates.append(f"{origin}/sitemap.xml")
        seen_maps: set[str] = set()
        frontier = [(c, 0) for c in dict.fromkeys(candidates)]
        while frontier and len(seen_maps) < opts.max_sitemaps:
            sm_url, depth = frontier.pop(0)
            if sm_url in seen_maps:
                continue
            seen_maps.add(sm_url)
            body = await fetch_xml(sm_url)
            if body is None:
                continue
            try:
                urls, children = parse_sitemap(body)
            except FetchError as e:
                log.info("ignoring sitemap %s: %s", sm_url, e)
                continue
            pages.extend(urls)
            if depth + 1 < MAX_SITEMAP_DEPTH:
                frontier.extend((c, depth + 1) for c in children)

    queue: list[str] = []
    queued: set[str] = set()  # dedupe keys
    key = opts.dedupe_key or (lambda u: u)

    def enqueue(url: str) -> None:
        try:
            n = normalize_url(url)
        except ValueError:  # e.g. a link with an impossible port
            return
        if opts.selector is not None and not opts.selector.in_scope(n):
            return
        k = key(n)
        if k not in queued:
            if wanted(n):
                queued.add(k)
                queue.append(n)
        elif n.startswith("https://"):
            # the same page is waiting under its plain-http address: ask for the https one
            for i, waiting in enumerate(queue):
                if waiting.startswith("http://") and key(waiting) == k:
                    queue[i] = n

    sitemap_found = False

    async def add_sitemap_urls() -> None:
        nonlocal sitemap_found
        found: list[str] = []
        left = remaining()
        if left is not None and opts.deadline_s is not None:
            left = min(left, opts.deadline_s * SITEMAP_DEADLINE_SHARE)
        try:
            await asyncio.wait_for(discover_sitemap_urls(found), left)
        except TimeoutError:
            stats.timed_out = True
        sitemap_found = bool(found)
        for u in found:
            enqueue(u)

    # start URLs are always crawled (subject to robots + patterns), then sitemap URLs
    for s in start_urls:
        enqueue(s)
    first_pages = set(queue)
    # Prioritised or redirect-following crawls fetch the start pages first: their links and
    # redirect target decide what comes next.
    start_phase = opts.selector is not None or opts.adopt_redirect is not None
    if config.use_sitemap and not start_phase:
        await add_sitemap_urls()

    emitted: set[str] = set()  # identities already yielded (canonical dedup)
    attempted = 0
    sem = asyncio.Semaphore(concurrency)

    async def process(url: str) -> list[CrawlItem]:
        async with sem:
            rules = await robots_for(url)
            if rules.error:
                return [CrawlFailure(url, f"robots.txt unreachable: {rules.error}")]
            if not rules.allowed(url):
                stats.robots_blocked += 1
                return []
            try:
                resp, body = await fetch(url)
            except UnsafeUrl as e:
                return [CrawlFailure(url, f"{type(e).__name__}: {e}", "unsafe")]
            except (IngestError, httpx.HTTPError, httpx.InvalidURL) as e:
                return [CrawlFailure(url, f"{type(e).__name__}: {e}")]
        if resp.status_code != 200:
            return [CrawlFailure(url, f"HTTP {resp.status_code}", "http", resp.status_code)]
        stats.ok_responses += 1
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        final_url = normalize_url(str(resp.url))
        if ctype == "application/pdf" or (not ctype and _is_pdf_url(final_url)):
            return [] if opts.skip_pdfs else [CrawledPdf(url=url, data=body)]
        if ctype not in ("text/html", "application/xhtml+xml"):
            return []  # non-HTML, non-PDF: skipped silently
        base = url  # what the page's own address is compared against
        if opts.adopt_redirect is not None and not any(same_domain(final_url, s) for s in sites):
            if url not in first_pages:
                return []  # redirected off the site: not this site's content
            base = final_url
            if opts.adopt_redirect(final_url):
                sites.append(final_url)
        html_text = body.decode(resp.encoding or "utf-8", errors="replace")
        try:
            page = await asyncio.to_thread(extract_page, html_text, str(resp.url))
        except Exception as e:  # a page we cannot parse must not end the crawl
            log.info("extraction failed: %s", type(e).__name__)
            page = None
        if page is not None:
            # before any filtering: a quote form is often on a page that gets no slot
            stats.features.extend(page.features)
        if page is not None and opts.selector is not None:
            opts.selector.observe(url, final_url, page, is_start=url in first_pages)
        if page is None or not page.text:
            # a page without text can still carry the site's navigation
            if page is not None and opts.links_with_sitemap:
                for link in page.links:
                    enqueue(link)
            return [CrawlFailure(url, "no extractable content", "no_content")]
        identity = final_url if same_domain(final_url, base) else base
        if page.canonical:
            try:
                canon = normalize_url(page.canonical)
            except ValueError:
                canon = None
            if canon and urlsplit(canon).scheme in ("http", "https") and same_domain(canon, base):
                identity = canon
        for link in page.links:
            # linked PDFs are always queued (same domain, patterns apply)
            if opts.links_with_sitemap or not sitemap_found or _looks_like_pdf(link):
                enqueue(link)
        return [
            CrawledPage(
                url=identity,
                fetched_url=final_url,
                title=page.title,
                text=page.text,
                language=page.language,
                content_hash=hashlib.sha256(page.text.encode("utf-8")).hexdigest(),
                is_start=url in first_pages,
                requested_url=url,
                nav_labels=page.nav_labels,
                schema_types=page.schema_types,
            )
        ]

    async def run_batch(batch: list[str]) -> list[list[CrawlItem]]:
        """Results of the fetches that finished before the deadline; the rest are cancelled."""
        tasks = [asyncio.create_task(process(u)) for u in batch]
        try:
            done, pending = await asyncio.wait(tasks, timeout=remaining())
        finally:
            for task in tasks:
                task.cancel()  # no-op for finished tasks
            await asyncio.gather(*tasks, return_exceptions=True)
        if pending:
            stats.timed_out = True
        return [task.result() for task in tasks if task in done]

    def keys_of(page: CrawledPage) -> set[str]:
        if opts.dedupe_key is None:
            return {page.url}
        return {key(u) for u in (page.url, page.fetched_url)}

    attempt_limit = opts.max_attempts or config.max_pages
    kept = 0  # pages yielded
    while queue and kept < config.max_pages and attempted < attempt_limit:
        if remaining() == 0:
            stats.timed_out = True
            break
        if start_phase:
            size = min(len(queue), config.max_pages)  # only start URLs so far
        else:
            if opts.selector is not None:
                queue.sort(key=opts.selector.priority, reverse=True)  # stable: ties stay put
            slots = config.max_pages - kept
            size = min(concurrency, slots, attempt_limit - attempted, len(queue))
        batch, queue[:] = queue[:size], queue[size:]
        attempted += len(batch)
        for items in await run_batch(batch):
            for item in items:
                if isinstance(item, CrawledPage):
                    same_as = keys_of(item)
                    if not emitted.isdisjoint(same_as):
                        # same canonical page reached under another URL
                        if opts.selector is not None:
                            stats.skipped.append((item, "duplicate"))
                            opts.selector.duplicate(item)
                            queue[:] = [u for u in queue if opts.selector.in_scope(u)]
                        continue
                    emitted.update(same_as)
                    queued.update(same_as)  # never fetch these forms again
                    if opts.dedupe_key is not None:
                        # forms that were queued before we knew they are this page
                        queue[:] = [u for u in queue if key(u) not in same_as]
                    if opts.selector is not None:
                        reason = opts.selector.reject(item)
                        if reason is not None:
                            stats.skipped.append((item, reason))
                            continue
                    kept += 1
                yield item
        if start_phase:
            start_phase = False
            if opts.selector is not None:
                opts.selector.end_start_phase(queue)
                queue[:] = [u for u in queue if opts.selector.in_scope(u)]
            if config.use_sitemap:
                await add_sitemap_urls()
        if delay > 0 and queue:
            left = remaining()
            await asyncio.sleep(delay if left is None else min(delay, left))
    stats.attempted = attempted
    stats.truncated = bool(queue)


_WS = re.compile(r"\s+")


def preview(text: str, n: int = 300) -> str:
    """Single-line preview for `bv ingest --dry-run`."""
    return _WS.sub(" ", text).strip()[:n]
