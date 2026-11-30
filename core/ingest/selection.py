"""Which pages of an unknown website are worth one of the few slots (assessment crawl).

Ranking happens before a fetch (from the address and the front page's navigation), rejection
after it (from what the page turned out to be).
"""

import re
from urllib.parse import unquote, urlsplit

from core.ingest.crawler import CrawledPage, PageData, url_key

MIN_PAGE_CHARS = 300  # of text without markup; less says nothing about the company
MAX_ARTICLES = 1
# after this many addresses of one directory redirected to pages already read, the rest of it
# is not fetched (a card per employee, each leading to the contact page)
_REDIRECTS_TO_GIVE_UP = 2

_MENU_MIN_LINES = 3
_MENU_LINE_SHARE = 0.6
_DEPTH_PENALTY = 1.5  # per path segment after the first
# Added for a link in the front page's navigation: it must beat an article and a pricing page,
# also when the slug has no keyword (an industry's own word for its service).
_NAV_BONUS = 4.0
_SECTION_SLUG_WORDS = 3
_ARTICLE_SLUG_WORDS = 5
_ARTICLE_SLUG_FACTOR = 0.3
_ARTICLE_URL_SCORE = -1.0  # below an unknown page, above an unwanted one
_ARTICLE_TYPES = frozenset({"Article", "BlogPosting", "NewsArticle"})
_QUESTION_WORDS = frozenset(
    "miksi miten näin nain milloin mikä mika mitä mita kuinka why how what when".split()
)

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
# Notices that say nothing about the business. They are long, so they are not kept even when
# there is a free slot: their text would crowd out the rest.
_LEGAL_PREFIXES = (
    ("tietosuoja", "privacy", "cookie", "eväste", "evaste", "integritet", "dataskydd")
    + ("kayttoehdot", "käyttöehdot", "toimitusehdot", "terms", "rekisteriseloste")
    + ("henkilotieto", "henkilötieto", "ilmoituskanava", "whistleblow")
)
# How customers reach the company (form, booking, chat, phone, email) matters to the report, so a
# contact page is kept however short it is.
_CONTACT_PREFIXES = ("yhteys", "yhteyd", "yhteyt", "contact", "kontakt")
# The index page of a blog or news section: teasers, rarely anything about the company.
_LISTING_SLUGS = frozenset(
    "blogi blogit blog blogs artikkelit artikkeli articles uutiset uutishuone news newsroom "
    "ajankohtaista ajankohtaiset tiedotteet nyheter aktuellt artiklar blogg bloggen".split()
)
_UNWANTED_PREFIXES = _LEGAL_PREFIXES + (
    ("blog", "uutis", "uutinen", "news", "ajankohtais", "artikkel", "article", "nyhet")
    + ("rekry", "career", "tyopaik")
    + ("työpaik", "avoimet", "lediga", "login", "kirjaudu", "ostoskori", "checkout")
    + ("wp-content", "wp-json", "category", "kategoria", "author")
)
_UNWANTED_WORDS = frozenset({"ura", "jobs", "tag", "tags", "page", "cart", "kassa", "feed"})

_LANGUAGE_SEGMENT = re.compile(r"(fi|en|sv)(?:-[a-z]{2})?")
_TITLE_SEPARATOR = re.compile(r"\s+[|–—-]\s+")  # "Page title | Site name"
_MARKUP = re.compile(r"[*_`|]+")
_LINE_PREFIX = re.compile(r"^[\s#>\-+]+")


def _segments(url: str) -> list[str]:
    return [s for s in unquote(urlsplit(url).path).lower().split("/") if s]


def language_prefix(url: str) -> str | None:
    """'/en/services' and '/en-gb' -> 'en'."""
    segments = _segments(url)
    match = _LANGUAGE_SEGMENT.fullmatch(segments[0]) if segments else None
    return match.group(1) if match else None


def _directory(url: str) -> str | None:
    """Host and parent path, or None for a top-level page."""
    segments = _segments(url)
    if len(segments) < 2:
        return None
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    return "/".join([host, *segments[:-1]])


def _tokens(segment: str) -> list[str]:
    segment = segment.rsplit(".", 1)[0] or segment  # drop .html / .php
    return [t for t in segment.replace("_", "-").split("-") if t]


def _article_url(url: str) -> bool:
    """A long or question-like slug."""
    segments = _segments(url)
    if not segments:
        return False
    tokens = _tokens(segments[-1])
    return len(tokens) >= _ARTICLE_SLUG_WORDS or bool(tokens and tokens[0] in _QUESTION_WORDS)


def _article_title(title: str) -> bool:
    head = _TITLE_SEPARATOR.split(title.strip())[0].strip().lower()
    words = head.split()
    return head.endswith("?") or bool(words and words[0] in _QUESTION_WORDS)


def page_priority(url: str, *, in_nav: bool = False) -> float:
    """Higher is more likely to say what the company does."""
    parts = urlsplit(url)
    segments = _segments(url)
    if not segments and not parts.query:
        return 100.0
    penalty = _DEPTH_PENALTY * max(0, len(segments) - 1) + (2.0 if parts.query else 0.0)
    best = 0.0
    for segment in segments:
        segment = segment.rsplit(".", 1)[0] or segment
        tokens = _tokens(segment)
        words = [segment, *tokens]
        if any(w in _UNWANTED_WORDS or w.startswith(_UNWANTED_PREFIXES) for w in words):
            return -10.0 - penalty + (_NAV_BONUS if in_nav else 0.0)
        # A section is named "palvelut" or "tietoa-meista". A longer or numbered slug that
        # mentions a keyword is often an article or a campaign.
        wordy = len(tokens) > _SECTION_SLUG_WORDS or any(t.isdigit() for t in tokens)
        factor = _ARTICLE_SLUG_FACTOR if wordy and not in_nav else 1.0
        for score, prefixes in _WANTED:
            if any(w.startswith(prefixes) for w in words):
                best = max(best, score * factor)
    if in_nav:
        return best - penalty + _NAV_BONUS
    if _article_url(url):
        return _ARTICLE_URL_SCORE - penalty
    return best - penalty


def _slug(url: str) -> str:
    """The last path segment without a file extension ('' for the root)."""
    segments = _segments(url)
    return (segments[-1].rsplit(".", 1)[0] or segments[-1]) if segments else ""


def _slug_starts(url: str, prefixes: tuple[str, ...]) -> bool:
    slug = _slug(url)
    return bool(slug) and any(word.startswith(prefixes) for word in [slug, *_tokens(slug)])


def plain_line(line: str) -> str:
    """A line of extracted markdown without its markup."""
    return " ".join(_MARKUP.sub(" ", _LINE_PREFIX.sub("", line)).split())


def _is_thin(page: CrawledPage) -> bool:
    lines = [plain for line in page.text.splitlines() if (plain := plain_line(line))]
    if len(" ".join(lines)) < MIN_PAGE_CHARS:
        return True
    in_menu = sum(line.casefold() in page.nav_labels for line in lines)
    return len(lines) >= _MENU_MIN_LINES and in_menu / len(lines) > _MENU_LINE_SHARE


class PageSelector:
    """The assessment's choices for one crawl (stateful: one instance per crawl).

    `submitted` is the address the visitor typed: its page decides the crawl's language.
    """

    def __init__(self, submitted: str) -> None:
        self._submitted = url_key(submitted)
        # (language, unprefixed addresses are another language), per start page
        self._submitted_scope: tuple[str | None, bool] | None = None
        self._other_scope: tuple[str | None, bool] | None = None
        self._scope: tuple[str | None, bool] = (None, False)  # in force after the start pages
        self._nav: set[str] = set()  # keys of the links in the start pages' navigation
        self._articles: set[str] = set()  # keys of the article pages given a slot
        self._redirected: dict[str, int] = {}  # directory -> redirects into pages already read

    def observe(self, url: str, final_url: str, page: PageData, *, is_start: bool) -> None:
        """Every parsed page, before its links are queued."""
        if not is_start:
            return  # other pages' <nav> can be "previous / next article"
        prefix = language_prefix(final_url)
        # does the page say that some other language lives at addresses without a prefix?
        unprefixed_is_other = prefix is not None and any(
            tag != "x-default" and tag.split("-")[0] != prefix and language_prefix(href) is None
            for tag, href in page.alternates
        )
        scope = (prefix or page.language, unprefixed_is_other)
        if url_key(url) == self._submitted:
            self._submitted_scope = scope
        else:
            self._other_scope = scope
        for link in page.nav_links:
            try:
                self._nav.add(url_key(link))
            except ValueError:
                continue

    def end_start_phase(self, queued: list[str]) -> None:
        self._scope = self._submitted_scope or self._other_scope or (None, False)
        if queued and not any(self.in_scope(u) for u in queued):
            self._scope = (None, False)  # a wrong guess must not empty the site

    def in_scope(self, url: str) -> bool:
        """Whether the address is worth queuing: the language being read, and not in a
        directory that only leads to pages already read."""
        if self._redirected.get(_directory(url) or "", 0) >= _REDIRECTS_TO_GIVE_UP:
            return False
        language, unprefixed_is_other = self._scope
        if language is None:
            return True
        prefix = language_prefix(url)
        return not unprefixed_is_other if prefix is None else prefix == language

    def duplicate(self, page: CrawledPage) -> None:
        directory = _directory(page.requested_url)
        if directory and url_key(page.requested_url) != url_key(page.fetched_url):
            self._redirected[directory] = self._redirected.get(directory, 0) + 1

    def priority(self, url: str) -> float:
        return page_priority(url, in_nav=url_key(url) in self._nav)

    def reject(self, page: CrawledPage) -> str | None:
        """Why the page does not get a slot, or None to keep it."""
        if page.is_start:
            return None
        if _slug_starts(page.fetched_url, _LEGAL_PREFIXES):
            return "legal"
        if _slug_starts(page.fetched_url, _CONTACT_PREFIXES):
            return None
        if _slug(page.fetched_url) in _LISTING_SLUGS:
            return "listing"
        if _is_thin(page):
            return "thin"
        addresses = (page.url, page.fetched_url, page.requested_url)
        if any(url_key(a) in self._nav for a in addresses if a):
            return None  # what the company puts in its menu is not an SEO article
        if (
            _article_url(page.fetched_url)
            or _article_title(page.title)
            or page.schema_types & _ARTICLE_TYPES
        ):
            if len(self._articles) >= MAX_ARTICLES:
                return "article"
            self._articles.add(url_key(page.url))
        return None

    def is_article(self, page: CrawledPage) -> bool:
        """Whether the page was kept as the crawl's article."""
        return url_key(page.url) in self._articles
