"""Which pages of an unknown website are worth one of the few slots (assessment crawl).

Ranking happens before a fetch (from the address and the front page's navigation), rejection
after it (from what the page turned out to be).
"""

import re
from urllib.parse import unquote, urlsplit

from core.ingest.crawler import CrawledPage, PageData, url_key

MIN_PAGE_CHARS = 300  # of text without markup; less says nothing about the company
MAX_ARTICLES = 1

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
_UNWANTED_PREFIXES = (
    ("blog", "uutis", "uutinen", "news", "ajankohtais", "artikkel", "article", "nyhet")
    + ("tietosuoja", "privacy", "cookie", "eväste", "evaste", "integritet", "dataskydd")
    + ("kayttoehdot", "käyttöehdot", "toimitusehdot", "terms", "rekry", "career", "tyopaik")
    + ("työpaik", "avoimet", "lediga", "login", "kirjaudu", "ostoskori", "checkout")
    + ("wp-content", "wp-json", "category", "kategoria", "author")
)
_UNWANTED_WORDS = frozenset({"ura", "jobs", "tag", "tags", "page", "cart", "kassa", "feed"})

_TITLE_SEPARATOR = re.compile(r"\s+[|–—-]\s+")  # "Page title | Site name"
_MARKUP = re.compile(r"[*_`|]+")
_LINE_PREFIX = re.compile(r"^[\s#>\-+]+")


def _segments(url: str) -> list[str]:
    return [s for s in unquote(urlsplit(url).path).lower().split("/") if s]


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
    """The assessment's choices for one crawl (stateful: one instance per crawl)."""

    def __init__(self) -> None:
        self._nav: set[str] = set()  # keys of the links in the start pages' navigation
        self._articles = 0

    def observe(self, url: str, page: PageData, *, is_start: bool) -> None:
        """Every parsed page, before its links are queued."""
        if not is_start:
            return  # other pages' <nav> can be "previous / next article"
        for link in page.nav_links:
            try:
                self._nav.add(url_key(link))
            except ValueError:
                continue

    def priority(self, url: str) -> float:
        return page_priority(url, in_nav=url_key(url) in self._nav)

    def reject(self, page: CrawledPage) -> str | None:
        """Why the page does not get a slot, or None to keep it."""
        if page.is_start:
            return None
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
            if self._articles >= MAX_ARTICLES:
                return "article"
            self._articles += 1
        return None
