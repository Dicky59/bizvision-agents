"""The bounded crawl of a visitor-supplied website, and the crawler options behind it."""

import asyncio

import httpx
import pytest

from core.ingest.crawler import CrawlFailure, CrawlOptions, CrawlReport, crawl
from core.ingest.selection import page_priority
from core.ingest.site_crawl import (
    SITE_MAX_PAGE_CHARS,
    SiteCrawl,
    cache_key,
    crawl_site,
    start_urls_for,
)
from core.tenants.config import IngestConfig
from tests.test_crawler import Site, html_page, pages, resolve_public, sitemap

BASE = "https://example.com"


async def run_site(handler, url: str = BASE, **kw: object) -> SiteCrawl:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await crawl_site(url, client, resolver=resolve_public, delay=0, **kw)  # type: ignore[arg-type]


def paths(result: SiteCrawl) -> list[str]:
    return [httpx.URL(p.url).path for p in result.pages]


# ---------------------------------------------------------------- policy helpers


@pytest.mark.parametrize(
    ("better", "worse"),
    [
        ("/", "/palvelut"),
        ("/palvelut", "/blogi/palvelut-uudistuvat"),
        ("/services", "/privacy"),
        ("/tjanster", "/nyheter"),
        ("/meista", "/ura"),
        ("/yhteystiedot", "/jokin-sivu"),
        ("/ota-yhteytta", "/tietosuojaseloste"),
        ("/palvelut", "/palvelut/a/b/c"),
        ("/yritys", "/yritys?sivu=2"),
        ("/jokin", "/ajankohtaista/uutinen"),
        ("/jokin", "/rekisteriseloste"),
        # slugs seen on a real site: keyword-stuffed campaign pages must not win the slots
        ("/palvelut", "/jasenedut/liittymat-ja-it-palvelut"),
        ("/yhteystiedot", "/jasenedut/20-alennusta-kaikista-tuotteista"),
        ("/palvelut/kirjanpito", "/jasenedut/palveluopasilmoitus-20"),
        ("/tietoa-meista", "/miksi-nettisivusi-ovat-hiljaa-vaikka-palvelusi-on-kunnossa"),
    ],
)
def test_page_priority_order(better: str, worse: str) -> None:
    assert page_priority(BASE + better) > page_priority(BASE + worse)


@pytest.mark.parametrize("path", ["/kuura", "/restaurant", "/stage", "/vintage"])
def test_unwanted_words_do_not_match_inside_other_words(path: str) -> None:
    assert page_priority(BASE + path) == 0


def test_cache_key_separates_paths_on_shared_domains() -> None:
    assert cache_key("https://facebook.com/firm-a") != cache_key("https://facebook.com/firm-b")
    assert cache_key(f"{BASE}/x?id=1") != cache_key(f"{BASE}/x?id=2")


def test_cache_key_ignores_scheme_www_and_trailing_slash() -> None:
    assert cache_key("http://WWW.Example.com/palvelut/") == cache_key(f"{BASE}/palvelut")
    assert cache_key(BASE) == "example.com/"


def test_start_urls_are_homepage_plus_deeper_page_except_on_shared_hosts() -> None:
    assert start_urls_for(BASE) == [f"{BASE}/"]
    assert start_urls_for(f"{BASE}/en") == [f"{BASE}/", f"{BASE}/en"]
    for url in ("https://facebook.com/firm", "https://sites.google.com/view/firm"):
        assert start_urls_for(url) == [url]


# ---------------------------------------------------------------- page selection


async def test_useful_pages_win_over_a_blog_heavy_sitemap() -> None:
    posts = [f"/blogi/kirjoitus-{i}" for i in range(30)]
    routes: dict = {
        "/": html_page("Etusivu", body_links=("/palvelut", "/yhteystiedot")),
        "/palvelut": html_page("Palvelut"),
        "/yhteystiedot": html_page("Yhteystiedot"),
        "/meista": html_page("Meista"),
        "/sitemap.xml": sitemap(*[BASE + p for p in [*posts, "/meista"]]),
    }
    routes.update({p: html_page(p) for p in posts})
    result = await run_site(Site(routes).handler, max_pages=4)
    # homepage links count although there is a sitemap
    assert paths(result) == ["/", "/palvelut", "/meista", "/yhteystiedot"]
    assert result.outcome == "ok" and result.cacheable and not result.timed_out


async def test_redirected_front_page_stays_first() -> None:
    routes: dict = {
        "/": httpx.Response(302, headers={"location": "/henkiloasiakkaat"}),
        "/henkiloasiakkaat": html_page("Etusivu", links=("/palvelut",)),
        "/palvelut": html_page("Palvelut"),
    }
    result = await run_site(Site(routes).handler)
    assert paths(result) == ["/henkiloasiakkaat", "/palvelut"]


async def test_submitted_deep_page_is_included() -> None:
    routes: dict = {"/": html_page("Etusivu"), "/en/company": html_page("Company")}
    result = await run_site(Site(routes).handler, f"{BASE}/en/company")
    assert sorted(paths(result)) == ["/", "/en/company"]
    assert result.cache_key == "example.com/en/company"


async def test_shared_host_reads_only_the_submitted_page() -> None:
    site = Site(
        {
            "/firm-a": html_page("Firm A", links=("/firm-b",)),
            "/firm-b": html_page("Firm B"),
            "/": html_page("Platform front page"),
            "/sitemap.xml": sitemap("https://facebook.com/firm-b"),
        },
        host="facebook.com",
    )
    result = await run_site(site.handler, "https://facebook.com/firm-a")
    assert paths(result) == ["/firm-a"]
    assert [p for p in site.requests if p != "/robots.txt"] == ["/firm-a"]


async def test_redirect_to_another_domain_moves_the_crawl_there() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, req.url.path
        if host == "firm.test":
            return httpx.Response(301, headers={"location": f"https://firm-new.test{path}"})
        routes = {
            "/": html_page("Etusivu", links=("/palvelut",)),
            "/palvelut": html_page("Palvelut"),
            "/meista": html_page("Meista"),
            "/sitemap.xml": None,
        }
        if path == "/sitemap.xml":
            return sitemap("https://firm-new.test/meista")
        body = routes.get(path)
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})

    result = await run_site(handler, "https://firm.test")
    assert sorted(p.url for p in result.pages) == [
        "https://firm-new.test/",
        "https://firm-new.test/meista",
        "https://firm-new.test/palvelut",
    ]
    assert result.domain == "firm.test"  # identity stays what the visitor submitted


async def test_inner_page_redirecting_off_site_is_dropped() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "other.test":
            return httpx.Response(
                200, text=html_page("Someone else"), headers={"content-type": "text/html"}
            )
        if req.url.path == "/":
            return httpx.Response(
                200,
                text=html_page("Etusivu", links=("/kauppa",)),
                headers={"content-type": "text/html"},
            )
        if req.url.path == "/kauppa":
            return httpx.Response(302, headers={"location": "https://other.test/shop"})
        return httpx.Response(404)

    result = await run_site(handler)
    assert paths(result) == ["/"]


async def test_redirect_to_a_shared_host_keeps_the_page_but_follows_no_links() -> None:
    requested: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        requested.append(f"{req.url.host}{req.url.path}")
        if req.url.host == "firm.test" and req.url.path == "/":
            return httpx.Response(302, headers={"location": "https://www.facebook.com/firm"})
        if req.url.path == "/firm":
            return httpx.Response(
                200,
                text=html_page("Firm", links=("/another-firm",)),
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    result = await run_site(handler, "https://firm.test")
    assert [p.url for p in result.pages] == ["https://www.facebook.com/firm"]
    assert "www.facebook.com/another-firm" not in requested


async def test_pdfs_are_never_fetched() -> None:
    site = Site(
        {
            "/": html_page("Etusivu", links=("/esite.pdf",)),
            "/sitemap.xml": sitemap(f"{BASE}/hinnasto.pdf"),
        }
    )
    await run_site(site.handler)
    assert not any(p.endswith(".pdf") for p in site.requests)


async def test_page_text_is_capped() -> None:
    extra = "".join(f"<p>Lisää tekstiä numero {i} palveluistamme.</p>" for i in range(1000))
    result = await run_site(Site({"/": html_page("Etusivu", extra=extra)}).handler)
    assert len(result.pages[0].text) == SITE_MAX_PAGE_CHARS


async def test_oversized_responses_are_refused() -> None:
    huge = html_page("Etusivu", extra="x" * (2 * 1024 * 1024))
    result = await run_site(Site({"/": huge}).handler)
    assert result.outcome == "unreachable"
    assert "ResponseTooLarge" in result.failures[0].reason


# ---------------------------------------------------------------- one page, several addresses


def respond(body: str | None) -> httpx.Response:
    if body is None:
        return httpx.Response(404)
    return httpx.Response(200, text=body, headers={"content-type": "text/html"})


async def test_http_and_https_links_to_one_page_are_one_request() -> None:
    requested: list[str] = []
    routes = {
        "/": html_page("Etusivu", links=("/palvelut",)),
        "/palvelut": html_page(
            "Palvelut",
            links=(
                "http://www.example.com/jarjestelyt",
                "https://example.com/jarjestelyt/",
                "/jarjestelyt?utm_source=banneri",
            ),
        ),
        "/jarjestelyt": html_page("Jarjestelyt"),
    }

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path.rstrip("/") or "/"
        if path == "/jarjestelyt":
            requested.append(str(req.url))
        return respond(routes.get(path))

    result = await run_site(handler)
    assert len(requested) == 1 and requested[0].startswith("https://")
    assert len(result.pages) == 3


async def test_failure_of_another_form_of_a_read_page_is_not_reported() -> None:
    """The canonical address of a page we read answers with an error."""

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return respond(html_page("Etusivu", links=("/vanha/sivu", "/sivu")))
        if req.url.path == "/vanha/sivu":
            return respond(html_page("Sivu", canonical=f"{BASE}/sivu"))
        if req.url.path == "/sivu":
            return httpx.Response(500)
        return httpx.Response(404)

    result = await run_site(handler)
    assert sorted(paths(result)) == ["/", "/sivu"]
    assert result.failures == []


async def test_redirect_target_is_not_fetched_again() -> None:
    requested: list[str] = []
    links = ("/a-vanha", "/b", "/c", "/d", "/e", "/uusi")

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        requested.append(path)
        if path == "/":
            return respond(html_page("Etusivu", links=links))
        if path == "/a-vanha":
            return httpx.Response(301, headers={"location": "/uusi"})
        return respond(html_page(path) if path in (*links, "/uusi") else None)

    result = await run_site(handler)
    assert requested.count("/uusi") == 1  # reached by the redirect only
    assert paths(result).count("/uusi") == 1


# ---------------------------------------------------------------- which pages get a slot


def short_page(title: str, text: str, nav: tuple[tuple[str, str], ...] = ()) -> str:
    menu = "".join(f'<a href="{href}">{label}</a>' for href, label in nav)
    return (
        f"<html lang='fi'><head><title>{title}</title></head><body><nav>{menu}</nav>"
        f"<main><p>{text}</p></main></body></html>"
    )


async def test_menu_pages_win_over_keyword_articles() -> None:
    """A service page named with the industry's own word has no keyword in its address."""
    article = "/nain-valitset-oikean-palvelun-yrityksellesi"
    routes: dict = {
        "/": html_page("Etusivu", links=("/kirjanpito", "/palkanlaskenta"), body_links=(article,)),
        "/kirjanpito": html_page("Kirjanpito"),
        "/palkanlaskenta": html_page("Palkanlaskenta"),
        article: html_page("Opas"),
    }
    result = await run_site(Site(routes).handler, max_pages=3)
    assert paths(result) == ["/", "/kirjanpito", "/palkanlaskenta"]
    assert page_priority(f"{BASE}/kirjanpito", in_nav=True) > page_priority(BASE + "/hinnasto")
    assert page_priority(f"{BASE}{article}") < page_priority(f"{BASE}/jokin")


@pytest.mark.parametrize(
    ("path", "title", "head"),
    [
        ("/nain-saastat-aikaa-taloushallinnossa", "Opas", ""),
        ("/a", "Kannattaako kirjanpito ulkoistaa?", ""),
        ("/a", "Miten valita tilitoimisto | Firma Oy", ""),
        (
            "/a",
            "Opas",
            '<script type="application/ld+json">{"@graph":[{"@type":"BlogPosting"}]}</script>',
        ),
    ],
)
async def test_only_one_article_gets_a_slot(path: str, title: str, head: str) -> None:
    first, second = f"{path}-1", f"{path}-2"
    others = ("/x", "/y")
    routes: dict = {"/": html_page("Etusivu", body_links=(first, second, *others))}
    routes.update({p: html_page(title, head=head) for p in (first, second)})
    routes.update({p: html_page(p) for p in others})
    result = await run_site(Site(routes).handler)
    assert len([p for p in paths(result) if p in (first, second)]) == 1
    assert set(others) <= set(paths(result))
    assert [reason for _, reason in result.skipped] == ["article"]


async def test_the_kept_article_is_cut_short() -> None:
    extra = "".join(f"<p>Lisää tekstiä numero {i} verotuksesta.</p>" for i in range(300))
    routes: dict = {
        "/": html_page(
            "Etusivu", body_links=("/kannattaako-yrityksen-ulkoistaa-koko-talous", "/a")
        ),
        "/kannattaako-yrityksen-ulkoistaa-koko-talous": html_page("Opas", extra=extra),
        "/a": html_page("A", extra=extra),
    }
    result = await run_site(Site(routes).handler)
    sizes = {httpx.URL(p.url).path: len(p.text) for p in result.pages}
    assert sizes["/kannattaako-yrityksen-ulkoistaa-koko-talous"] == 2000
    assert sizes["/a"] > 2000


@pytest.mark.parametrize(
    "path",
    ["/yhteystiedot", "/ota-yhteytta", "/fi/yhteydenotto", "/contact-us", "/kontakt.html"],
)
async def test_short_contact_pages_are_kept(path: str) -> None:
    routes: dict = {
        "/": html_page("Etusivu", links=(path,)),
        path: short_page("Yhteys", "Soita 010 000 000."),
    }
    result = await run_site(Site(routes).handler)
    assert paths(result) == ["/", path]


@pytest.mark.parametrize("path", ["/artikkelit", "/blogi", "/fi/uutiset", "/news"])
async def test_listing_pages_get_no_slot_but_their_links_are_followed(path: str) -> None:
    child = f"{path}/uusi-toimisto"
    routes: dict = {
        "/": html_page("Etusivu", links=(path,)),
        path: html_page("Listaus", body_links=(child,)),
        child: html_page("Uusi toimisto"),
    }
    result = await run_site(Site(routes).handler)
    assert paths(result) == ["/", child]
    assert [reason for _, reason in result.skipped] == ["listing"]


async def test_articles_in_the_menu_are_not_capped() -> None:
    slugs = ("/yrityksen-koko-talous-yhdesta-paikasta", "/apua-arjen-paperit-ja-palkat")
    routes: dict = {"/": html_page("Etusivu", links=slugs)}
    routes.update({p: html_page("Mita teemme?") for p in slugs})
    result = await run_site(Site(routes).handler)
    assert sorted(paths(result)) == sorted(("/", *slugs))


async def test_thin_and_menu_pages_free_their_slot_for_other_pages() -> None:
    menu = tuple(
        (f"/m{i}", f"Valikon pitka linkkiteksti numero {i} palveluihin") for i in range(12)
    )
    menu_text = "</p><p>".join(label for _, label in menu)
    routes: dict = {
        "/": html_page("Etusivu", body_links=("/palvelut", "/tarjouspyynto", "/z-sivu")),
        "/palvelut": short_page("Palvelut", menu_text, menu),
        "/tarjouspyynto": short_page("Tarjouspyynto", "Jata tarjouspyynto."),
        "/z-sivu": html_page("Z"),
    }
    result = await run_site(Site(routes).handler, max_pages=2)
    assert paths(result) == ["/", "/z-sivu"]
    assert sorted((httpx.URL(u).path, r) for u, r in result.skipped) == [
        ("/palvelut", "thin"),
        ("/tarjouspyynto", "thin"),
    ]


@pytest.mark.parametrize(
    "path", ["/rekisteriseloste", "/artikkelit/tietosuojaseloste-ios", "/ilmoituskanava", "/terms"]
)
async def test_legal_pages_get_no_slot_even_when_one_is_free(path: str) -> None:
    routes: dict = {"/": html_page("Etusivu", links=(path,)), path: html_page("Seloste")}
    result = await run_site(Site(routes).handler)
    assert paths(result) == ["/"]
    assert [reason for _, reason in result.skipped] == ["legal"]


async def test_short_start_page_is_kept() -> None:
    result = await run_site(Site({"/": short_page("Firma", "Putkityot Tampereella.")}).handler)
    assert paths(result) == ["/"] and result.outcome == "ok"


async def test_thin_pages_are_used_when_there_is_nothing_else() -> None:
    """The front page has no text; a tiny site must not read as unreadable."""
    routes: dict = {
        "/": "<html><body><nav><a href='/meista'></a></nav></body></html>",
        "/meista": short_page("Meista", "Putkityot Tampereella."),
    }
    result = await run_site(Site(routes).handler)
    assert result.outcome == "ok" and paths(result) == ["/meista"]


async def test_failed_pages_do_not_use_up_slots_but_attempts_are_bounded() -> None:
    dead = tuple(f"/palvelut-{i}" for i in range(20))
    site = Site({"/": html_page("Etusivu", body_links=("/a", *dead)), "/a": html_page("A")})
    result = await run_site(site.handler, max_pages=3)
    assert paths(result) == ["/"]
    pages_asked = [p for p in site.requests if p not in ("/robots.txt", "/sitemap.xml")]
    assert len(pages_asked) == 8  # 3 slots + 5 extra attempts

    site = Site(
        {
            "/": html_page("Etusivu", body_links=("/palvelut-0", "/a", "/b")),
            "/a": html_page("A"),
            "/b": html_page("B"),
        }
    )
    result = await run_site(site.handler, max_pages=3)
    assert paths(result) == ["/", "/a", "/b"]


async def test_image_links_and_hubspot_parameters_cost_no_fetches() -> None:
    links = ("/a.jpg", "/files/B.PNG", "/logo.svg", "/palvelut?hsLang=fi", "/?hsLang=fi")
    site = Site(
        {"/": html_page("Etusivu", links=("/palvelut", *links)), "/palvelut": html_page("P")}
    )
    await run_site(site.handler)
    asked = [p for p in site.requests if p not in ("/robots.txt", "/sitemap.xml")]
    assert asked == ["/", "/palvelut"]


async def test_a_directory_that_only_redirects_to_a_read_page_is_given_up() -> None:
    cards = tuple(f"/contacts/henkilo-{i}" for i in range(12))
    asked: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        asked.append(path)
        if path == "/":
            return respond(html_page("Etusivu", links=("/yhteystiedot",), body_links=cards))
        if path in cards:
            return httpx.Response(301, headers={"location": "/yhteystiedot"})
        return respond(html_page(path) if path == "/yhteystiedot" else None)

    result = await run_site(handler)
    assert sorted(paths(result)) == ["/", "/yhteystiedot"]
    assert len([p for p in asked if p in cards]) <= 4  # at most the batch that revealed it


# ---------------------------------------------------------------- detected features


async def test_features_come_from_every_fetched_page_also_dropped_ones() -> None:
    """The quote form sits on a page too thin to get a slot, or with no text at all."""
    quote_form = "<form><input type='email'><button>Pyydä tarjous</button></form>"
    chat = '<script src="https://service.giosg.com/live2/1"></script>'
    routes: dict = {
        "/": html_page("Etusivu", links=("/tarjouspyynto", "/tyhja"), extra=chat),
        "/tarjouspyynto": short_page("Tarjouspyynto", "Jata pyynto.").replace(
            "</main>", f"{quote_form}</main>"
        ),
        "/tyhja": "<html><body><script src='//code.tidio.co/x.js'></script></body></html>",
    }
    result = await run_site(Site(routes).handler)
    assert paths(result) == ["/"]
    assert [
        (f.kind, f.purpose or f.vendor, httpx.URL(f.page_url).path) for f in result.features
    ] == [
        ("chat", "Giosg", "/"),
        ("chat", "Tidio", "/tyhja"),
        ("form", "quote", "/tarjouspyynto"),
    ]


# ---------------------------------------------------------------- one language


def alternates(**versions: str) -> str:
    return "".join(
        f'<link rel="alternate" hreflang="{tag}" href="{BASE}{path}">'
        for tag, path in versions.items()
    )


EN_TEXT = "<p>" + "We help our customers with the services that you can see on this page. " * 12


def english_page(title: str, *, head: str = "", links: tuple[str, ...] = ()) -> str:
    menu = "".join(f'<a href="{h}">link</a>' for h in links)
    return (
        f"<html lang='en'><head><title>{title}</title>{head}</head><body><nav>{menu}</nav>"
        f"<main><h1>{title}</h1>{EN_TEXT}</p></main></body></html>"
    )


async def test_only_the_start_pages_language_is_crawled() -> None:
    site = Site(
        {
            "/": html_page("Etusivu", links=("/palvelut", "/en", "/en/services", "/fi/lisaa")),
            "/palvelut": html_page("Palvelut"),
            "/fi/lisaa": html_page("Lisaa"),
            "/en": english_page("Home"),
            "/en/services": english_page("Services"),
            "/sitemap.xml": sitemap(f"{BASE}/en-gb/about", f"{BASE}/sv/tjanster"),
        }
    )
    result = await run_site(site.handler)
    assert sorted(paths(result)) == ["/", "/fi/lisaa", "/palvelut"]
    assert not any(p.startswith(("/en", "/sv")) for p in site.requests)


async def test_submitted_english_page_skips_the_unprefixed_finnish_tree() -> None:
    site = Site(
        {
            "/": html_page("Etusivu", links=("/palvelut",)),
            "/palvelut": html_page("Palvelut"),
            "/en": english_page(
                "Home", head=alternates(fi="/", en="/en"), links=("/en/services", "/palvelut")
            ),
            "/en/services": english_page("Services"),
        }
    )
    result = await run_site(site.handler, f"{BASE}/en")
    # the homepage is always read, but its links are in the other language
    assert sorted(paths(result)) == ["/", "/en", "/en/services"]


async def test_front_page_redirecting_to_a_language_prefix_stays_in_it() -> None:
    routes: dict = {
        "/": httpx.Response(302, headers={"location": "/fi"}),
        "/fi": html_page("Etusivu", links=("/fi/palvelut", "/en/services")),
        "/fi/palvelut": html_page("Palvelut"),
        "/en/services": english_page("Services"),
    }
    result = await run_site(Site(routes).handler)
    assert sorted(paths(result)) == ["/fi", "/fi/palvelut"]


async def test_language_filter_never_empties_a_site() -> None:
    """A Finnish front page whose every link is under /en/."""
    routes: dict = {
        "/": html_page("Etusivu", links=("/en/a", "/en/b")),
        "/en/a": english_page("A"),
        "/en/b": english_page("B"),
    }
    result = await run_site(Site(routes).handler)
    assert sorted(paths(result)) == ["/", "/en/a", "/en/b"]


async def test_short_page_takes_the_sites_language() -> None:
    contact = short_page("Yhteystiedot", "Puhelin Sahkoposti Kayntiosoite. " * 12).replace(
        "lang='fi'", "lang='en'"
    )
    routes: dict = {
        "/": html_page("Etusivu", links=("/a", "/b", "/yhteystiedot")),
        "/a": html_page("A"),
        "/b": html_page("B"),
        "/yhteystiedot": contact,
    }
    result = await run_site(Site(routes).handler)
    assert [p.language for p in result.pages] == ["fi"] * 4


# ---------------------------------------------------------------- deadline


async def test_deadline_keeps_what_was_fetched_and_is_not_cached() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return httpx.Response(
                200,
                text=html_page("Etusivu", links=("/palvelut",)),
                headers={"content-type": "text/html"},
            )
        if req.url.path == "/palvelut":
            await asyncio.sleep(30)
        return httpx.Response(404)

    result = await run_site(handler, deadline_s=1.0)
    assert paths(result) == ["/"]
    assert result.timed_out and result.outcome == "ok" and not result.cacheable
    assert result.elapsed_s < 5


@pytest.mark.parametrize(("loaded", "cacheable"), [(4, False), (5, True)])
async def test_partial_crawl_is_cached_once_it_has_enough_pages(
    loaded: int, cacheable: bool
) -> None:
    fast = tuple(f"/p{i}" for i in range(loaded - 1))

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return respond(html_page("Etusivu", links=(*fast, "/hidas")))
        if req.url.path == "/hidas":
            await asyncio.sleep(30)
        return respond(html_page(req.url.path) if req.url.path in fast else None)

    result = await run_site(handler, deadline_s=1.5)
    assert len(result.pages) == loaded
    assert result.timed_out and result.outcome == "ok" and result.cacheable is cacheable


async def test_slow_sitemap_does_not_consume_the_whole_deadline() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/sitemap.xml":
            await asyncio.sleep(30)
        if req.url.path in ("/", "/palvelut"):
            return httpx.Response(
                200,
                text=html_page(req.url.path, links=("/palvelut",)),
                headers={"content-type": "text/html"},
            )
        return httpx.Response(404)

    result = await run_site(handler, deadline_s=2.0)
    assert sorted(paths(result)) == ["/", "/palvelut"]
    assert result.timed_out


async def test_hanging_robots_txt_ends_at_the_deadline() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(404)

    result = await run_site(handler, deadline_s=0.5)
    assert result.outcome == "unreachable" and result.timed_out and result.elapsed_s < 5


# ---------------------------------------------------------------- outcomes


def only(response: httpx.Response):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(404) if req.url.path != "/" else response

    return handler


@pytest.mark.parametrize(
    ("response", "outcome"),
    [
        (httpx.Response(403), "blocked"),
        (httpx.Response(429), "blocked"),
        (httpx.Response(500), "unreachable"),
        (httpx.Response(404), "unreachable"),
        (
            httpx.Response(
                200,
                text="<html><body><div id='app'></div></body></html>",
                headers={"content-type": "text/html"},
            ),
            "no_content",
        ),
        (
            httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"}),
            "no_content",
        ),
    ],
)
async def test_outcomes(response: httpx.Response, outcome: str) -> None:
    result = await run_site(only(response))
    assert result.outcome == outcome and not result.cacheable


async def test_robots_disallow_is_its_own_outcome() -> None:
    site = Site(
        {
            "/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /\n"),
            "/": html_page("Etusivu"),
        }
    )
    result = await run_site(site.handler)
    assert result.outcome == "robots_disallowed"
    assert "/" not in site.requests


async def test_connection_errors_are_reported_not_raised() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    result = await run_site(handler)
    assert result.outcome == "unreachable" and result.failures


async def test_private_address_is_unreachable() -> None:
    async def private(host: str) -> list[str]:
        return ["10.0.0.1"]

    transport = httpx.MockTransport(lambda r: httpx.Response(200, text="secret"))
    async with httpx.AsyncClient(transport=transport) as client:
        result = await crawl_site("https://evil.test", client, resolver=private, delay=0)
    assert result.outcome == "unreachable" and result.pages == []


# ---------------------------------------------------------------- crawler regressions


async def test_concurrent_first_requests_wait_for_robots_txt() -> None:
    """Two start URLs on one origin must not slip past a robots.txt that is still loading."""
    requested: list[str] = []

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            await asyncio.sleep(0.05)
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        requested.append(req.url.path)
        return httpx.Response(200, text=html_page("x"), headers={"content-type": "text/html"})

    result = await run_site(handler, f"{BASE}/yritys")
    assert [p for p in requested if p != "/sitemap.xml"] == []  # no page was fetched
    assert result.outcome == "robots_disallowed"


async def test_unreachable_robots_txt_fetches_nothing_and_does_not_crash() -> None:
    requested: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path in ("/robots.txt", "/sitemap.xml"):
            raise httpx.ReadTimeout("slow")
        requested.append(req.url.path)
        return httpx.Response(200, text=html_page("x"), headers={"content-type": "text/html"})

    config = IngestConfig(start_urls=[BASE])
    report = CrawlReport()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        items = [
            i async for i in crawl(config, client, resolver=resolve_public, delay=0, report=report)
        ]
    assert requested == [] and pages(items) == []
    assert isinstance(items[0], CrawlFailure) and "robots.txt unreachable" in items[0].reason


@pytest.mark.parametrize("options", [None, CrawlOptions(links_with_sitemap=True)])
async def test_malformed_links_do_not_end_the_crawl(options: CrawlOptions | None) -> None:
    bad = ("http://example.com:99999/x", "http://[broken", "https://exa mple.com:abc/")
    site = Site(
        {
            "/": html_page("Etusivu", links=(*bad, "/ok"), canonical="http://[broken"),
            "/ok": html_page("OK"),
        }
    )
    config = IngestConfig(start_urls=[BASE])
    async with httpx.AsyncClient(transport=httpx.MockTransport(site.handler)) as client:
        items = [
            i
            async for i in crawl(config, client, resolver=resolve_public, delay=0, options=options)
        ]
    assert sorted(p.url for p in pages(items)) == [f"{BASE}/", f"{BASE}/ok"]
