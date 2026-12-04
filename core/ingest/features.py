"""What a page's raw HTML shows the company already has: forms, chat and online booking.

Text extraction loses all of these, so they are read from the HTML before it. Only addresses and
loader snippets count, never page prose: privacy notices name vendors they merely mention.

A limit that matters: a widget injected by a tag manager or by the site's own scripts is not in
the HTML. **Finding nothing proves nothing.** HubSpot's general script (`hs-scripts.com`) loads
chat only if the account has it, so it is not counted as chat.

Vendor addresses checked against vendor docs or live deployments on 2026-11-30, except
Varaa.com, for which no documentation was found: it is matched by its domain alone. Oiva,
RevDash, Zefzhat and Leadoo (a common Finnish chatbot provider) were added from live sites
that the list missed.

A list of vendors always lags behind, so there are two weaker signals next to it, both marked
`certainty="possible"` and never counted as something the company has (`describe` gives None):

- an unlisted third-party script that the page's own code injects (`createElement('script')`), or
  one whose address names a chat: "possible chat, unrecognised";
- a link to a third-party app's login page (`app.<vendor>/...`, `/login`): "possible tool";
- an unlisted third-party script on a page whose element ids or comments name a chat: "possible
  chat";
- a link to an unlisted provider's booking page (`booking.`, `ajanvaraus`, or a link that says
  "Varaa aika"): "possible booking";
- on a page that is itself for booking, an embedded frame from another address (the company's
  own subdomain included) that is not a known service: "possible booking".

Every other third-party script host that is not a known analytics, consent or CDN service is
listed (kind `script`) so that the owner can look at it. A script whose host, path or markup
names a chat or a bot counts as a possible chat. These entries are for people only: they
never reach a prompt.
"""

import copy
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote, urljoin, urlsplit

from lxml import html as lxml_html

Kind = Literal["form", "chat", "booking", "tool", "script"]
# "possible": a weaker signal than a listed vendor. Never a claim that the company has it.
Certainty = Literal["detected", "possible"]
Purpose = Literal["quote", "booking", "contact", "unknown"]


@dataclass(frozen=True)
class DetectedFeature:
    """`purpose` is set for forms, `vendor` for chat, booking and embedded form services.
    No text of the site is carried: only these fixed values and the page's address."""

    kind: Kind
    page_url: str
    purpose: Purpose | None = None
    vendor: str | None = None  # for a possible chat, tool or script: the host
    certainty: Certainty = "detected"


# (vendor, host, path prefix) of a script or iframe. A host also matches its subdomains.
_CHAT: tuple[tuple[str, str, str], ...] = (
    ("Giosg", "giosg.com", ""),
    ("Ninchat", "ninchat.com", ""),
    ("Intercom", "widget.intercom.io", ""),
    ("Intercom", "js.intercomcdn.com", ""),
    ("Zendesk", "static.zdassets.com", "/ekr/snippet.js"),
    ("Zendesk", "v2.zopim.com", ""),
    ("Tidio", "code.tidio.co", ""),
    ("HubSpot", "usemessages.com", ""),
    ("LiveChat", "cdn.livechatinc.com", ""),
    ("Crisp", "client.crisp.chat", ""),
    ("Drift", "js.driftt.com", ""),
    ("Oiva", "app.oivasolutions.ai", ""),
    ("RevDash", "mf.revdot.ai", "/bot"),
    ("Zefzhat", "zefzhat-eu.appspot.com", ""),
    ("Leadoo", "bot.leadoo.com", ""),
)
# (vendor, engine host, container id prefix): one engine serves several widgets, so the chat
# counts only with its container on the page
_CHAT_CONTAINERS: tuple[tuple[str, str, str], ...] = (
    ("Groweo", "engine.groweo.com", "gw-inpage-chat"),
)
# an element or a comment that names a chat: "chat", "livechat", "chatbot", "Smart Chat"
_CHAT_NAME = re.compile(r"(?<![a-z])(?:live|smart)?[\s_-]?chat(?:bot)?(?![a-z])", re.I)
_BOOKING_LABEL = re.compile(r"^(?:booking|ajanvaraus)\.")
_BOOK_TEXT = re.compile(r"\bvaraa\s+(?:vastaanotto)?aika\b|\bbook (?:an )?appointment\b", re.I)
# loader addresses as they appear inside inline snippets; specific enough not to be a mention
_CHAT_SNIPPETS: tuple[tuple[str, str], ...] = (
    ("Giosg", "service.giosg.com"),
    ("Ninchat", "ninchat.com/js/"),
    ("Intercom", "widget.intercom.io/widget/"),
    ("Zendesk", "static.zdassets.com/ekr/snippet.js"),
    ("Tidio", "code.tidio.co/"),
    ("HubSpot", "usemessages.com/conversations-embed.js"),
    ("LiveChat", "cdn.livechatinc.com/tracking.js"),
    ("Crisp", "client.crisp.chat/l.js"),
    ("Drift", "js.driftt.com/"),
    ("Zefzhat", "zefzhat-eu.appspot.com"),
)
# for vendors not listed: a frame from elsewhere that calls itself a chat
_CHAT_FRAME = re.compile(r"(?<![a-z])(?:live[\s_-]?)?chat(?:bot)?(?![a-z])")
# the word "bot" on its own, or "chatbot": the name of a conversational widget. Other words that
# end in bot are not (a videobot is an interactive video, a robot a machine); the first version
# accepted them and gave a false hit.
_BOT = re.compile(r"(?<![a-z])(?:chat)?bot(?![a-z])")
# ... unless the name is about keeping bots out: anti-spam and bot-detection scripts
_ANTI_BOT = re.compile(r"detect|protect|block|spam|captcha|shield|guard|firewall|antibot")
UNKNOWN_VENDOR = "unrecognised vendor"
# Hosts that load analytics, consent tools, fonts, maps, video, payments or libraries. A script
# from one of them says nothing about chat, so it is neither flagged nor listed. VideoBot is an
# interactive video widget, not a chat, although its name ends in "bot".
_OTHER_SERVICES: tuple[str, ...] = (
    "google.com", "googletagmanager.com", "google-analytics.com", "googleapis.com",
    "gstatic.com", "doubleclick.net", "googlesyndication.com", "googleadservices.com",
    "youtube.com", "youtube-nocookie.com", "youtu.be", "ytimg.com", "recaptcha.net",
    "facebook.com", "facebook.net", "fbcdn.net", "instagram.com", "linkedin.com", "licdn.com",
    "twitter.com", "x.com", "tiktok.com", "pinterest.com", "vimeo.com", "vimeocdn.com",
    "hotjar.com", "clarity.ms", "cookiebot.com", "cookieinformation.com", "onetrust.com",
    "cookielaw.org", "usercentrics.eu", "jsdelivr.net", "cdnjs.cloudflare.com", "unpkg.com",
    "cloudflare.com", "jquery.com", "bootstrapcdn.com", "fontawesome.com", "typekit.net",
    "wp.com", "wordpress.org", "w.org", "gravatar.com", "schema.org", "w3.org", "adnxs.com",
    "hs-scripts.com", "hs-analytics.net", "hsforms.net", "stripe.com", "paypal.com",
    "klarna.com", "mailchimp.com", "list-manage.com", "chimpstatic.com", "apple.com",
    "microsoft.com", "office.com", "sentry.io", "trustpilot.com", "addthis.com",
    "piwik.pro", "cookieyes.com", "cdn-cookieyes.com", "hsappstatic.net", "videobot.com",
)  # fmt: skip
# a script that the page's own code creates, and the address it is given: `x.src = 'https://..'`,
# `x.src += ..` is not matched on purpose (it only continues an address), `{src: '//..'}` is
_CREATES_SCRIPT = re.compile(r"""createElement\(\s*['"]script['"]\s*\)""")
_ASSIGNED_SRC = re.compile(
    r"""(?:\.src|\bsrc['"]?)\s*[=:]\s*['"](?:https?:)?//([a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.[a-z]{2,})""",
    re.I,
)
_LOGIN_PATH = re.compile(r"(?:^|/)(?:log-?in|sign-?in|kirjaudu(?:-sisaan)?)(?:/|$|\.)", re.I)
_BOOKING: tuple[tuple[str, str], ...] = (
    ("Calendly", "calendly.com"),
    ("Cal.com", "cal.com"),
    ("Timma", "timma.fi"),
    ("Varaa.com", "varaa.com"),
    ("Assiscare", "booking.assiscare.com"),
)
# Microsoft Bookings shares its host with Outlook, so only these paths count. Found live as
# `/book/<calendar>@<domain>/`; the office365 host is the same product, not seen live.
_MS_BOOKINGS = re.compile(r"https://outlook\.office(?:365)?\.com/book/[^/\s\"'<>]+@", re.I)
# a page that is for booking, by its path and title
_BOOKING_PAGE = re.compile(r"ajanvaraus|varaa[\s-]*aika|booking|book[\s-]*an[\s-]*appointment")
# a vendor's own pages, linked from articles: not the company's booking page
_VENDOR_PAGES = ("/blog", "/help", "/docs", "/pricing", "/about", "/legal", "/privacy", "/terms")
# form services, embedded or linked; these forms have no <form> element of their own
_FORM_SERVICES: tuple[tuple[str, str, str], ...] = (
    ("HubSpot Forms", "hsforms.net", ""),
    ("HubSpot Forms", "share.hsforms.com", ""),
    ("Google Forms", "docs.google.com", "/forms/"),
    ("Google Forms", "forms.gle", ""),
    ("Typeform", "typeform.com", ""),
    ("Jotform", "jotform.com", ""),
    ("Microsoft Forms", "forms.office.com", ""),
    ("Microsoft Forms", "forms.cloud.microsoft", ""),
)
_FORM_SNIPPETS: tuple[tuple[str, str], ...] = (
    ("HubSpot Forms", "hbspt.forms.create"),
    # the newer embed builds the loader's address inside an inline script
    ("HubSpot Forms", "hsforms.net/forms/embed/"),
)
# of these hosts a plain link is as good as an embed; script hosts are not linked to
_LINKABLE_FORMS = frozenset({"Google Forms", "Microsoft Forms"})

_QUOTE = re.compile(r"tarjou|tarjous|hinta-?arvio|kilpailut|quote|offert|estimate")
_BOOKING_WORDS = re.compile(
    r"ajanvaraus|varaa[\s_-]*(?:aika|aja)|pöytävaraus|huoneistovaraus|boka[\s_-]*tid"
    r"|booking|appointment|reservation"
)
_CONTACT = re.compile(
    r"yhteydenotto|ota[\s_-]*yhteyt|yhteyst|yhteyttä|soittopyyn|lähetä[\s_-]*viesti|contact|kontakt"
)
_NEWSLETTER = re.compile(r"uutiskirj|newsletter|nyhetsbrev|subscribe|tilaajaksi|mailing[\s_-]*list")
_OTHER_FORMS = re.compile(
    r"cookie|consent|eväste|evaste|commentform|comment-form|työhakemus|tyohakemus|job-application"
)
_SEARCH = re.compile(r"\bsearch\b|searchform|search-form|\bhaku\b|hakulomake")
# permission to send marketing. "tarjouksia" there means promotions, not a quote the visitor asks
# for ("tarjouksen")
_MARKETING_CONSENT = re.compile(
    r"saa(?:\s+\w+){0,2}\s+lähettää|suostun|suoramarkkinoin|markkinointi(?:lupa|viest|tarkoit)"
    r"|(?:haluan|haluamme)\s+(?:saada|vastaanottaa|tilata)[^.]{0,60}?"
    r"(?:uutiskirj|tarjouksia|markkinoin)"
    r"|(?:send|receive|receiving)\b[^.]{0,60}?(?:offers|marketing|newsletter|promotion)"
    r"|marketing (?:messages|emails|e-mails|communications?|material)|marknadsföring"
)
# elements that can hold a consent sentence and its links
_TEXT_BLOCKS = frozenset({"label", "p", "li", "span", "div", "small", "legend", "td"})


def _host_matches(host: str, expected: str) -> bool:
    return host == expected or host.endswith(f".{expected}")


def _split(base: str, address: str) -> tuple[str, str] | None:
    try:
        parts = urlsplit(urljoin(base, address.strip()))
        return (parts.hostname or "").lower(), parts.path
    except ValueError:
        return None


def _service(base: str, address: str, table: Iterable[tuple[str, str, str]]) -> str | None:
    split = _split(base, address)
    if split is None:
        return None
    host, path = split
    return next(
        (v for v, h, prefix in table if _host_matches(host, h) and path.startswith(prefix)), None
    )


def _unlisted_chat_frame(base: str, frame: lxml_html.HtmlElement) -> bool:
    address = frame.get("src") or frame.get("data-src")
    split = _split(base, address) if address else None
    own = (urlsplit(base).hostname or "").removeprefix("www.")
    if split is None or not split[0] or _host_matches(split[0], own):
        return False
    return bool(_CHAT_FRAME.search(_words(frame.get("title"), frame.get("id"))))


def _own_root(url: str) -> str:
    """The site's own domain, crudely: the last two labels. A second-level suffix such as
    co.uk makes this too wide, which can only hide a hit, never invent one."""
    return ".".join((urlsplit(url).hostname or "").lower().split(".")[-2:])


def _third_party(base: str, host: str) -> bool:
    return bool(host) and not _host_matches(host, _own_root(base))


def _is_known(base: str, host: str) -> bool:
    """A host that has its own entry (a chat, booking or form vendor) or is a plain service."""
    address = f"https://{host}/"
    return (
        any(_host_matches(host, h) for h in _OTHER_SERVICES)
        or _service(base, address, _CHAT) is not None
        or _booking(base, address, is_link=False) is not None
        or _service(base, address, _FORM_SERVICES) is not None
    )


def _login_host(base: str, address: str) -> str | None:
    """The host of a link to another company's app login: `app.<vendor>/...` or a /login path."""
    split = _split(base, address)
    if split is None or not urlsplit(urljoin(base, address.strip())).scheme.startswith("http"):
        return None
    host, path = split
    if not _third_party(base, host) or _is_known(base, host):
        return None
    return host if host.startswith("app.") or _LOGIN_PATH.search(path) else None


def _booking_host(base: str, address: str, text: str) -> str | None:
    """The host of a link to booking at an unlisted provider: a `booking.` or `ajanvaraus.`
    address, or a link that says "book a time"."""
    split = _split(base, address)
    if split is None or not urlsplit(urljoin(base, address.strip())).scheme.startswith("http"):
        return None
    host, path = split
    if not _third_party(base, host) or _is_known(base, host):
        return None
    # at least three labels: booking.com is a hotel site, not "booking." at somebody's
    named = host.count(".") >= 2 and bool(_BOOKING_LABEL.match(host))
    return host if named or "ajanvaraus" in path.casefold() or _BOOK_TEXT.search(text) else None


def _names_chat(tree: lxml_html.HtmlElement) -> bool:
    """An element id or an HTML comment that names a chat."""
    comments = (c.text or "" for c in tree.xpath("//comment()"))
    return any(_CHAT_NAME.search(value) for value in [*tree.xpath("//*/@id"), *comments])


def _booking(base: str, address: str, *, is_link: bool) -> str | None:
    split = _split(base, address)
    if split is None:
        return None
    host, path = split
    for vendor, expected in _BOOKING:
        if not _host_matches(host, expected):
            continue
        front_page = path in ("", "/") and host in (expected, f"www.{expected}")
        if is_link and (front_page or path.startswith(_VENDOR_PAGES)):
            return None  # "powered by", or a mention of the vendor
        return vendor
    return None


def _embedded_host(base: str, frame: lxml_html.HtmlElement) -> str | None:
    """The host of a frame from another address that is no listed vendor or plain service."""
    address = frame.get("data-src") or frame.get("src")
    split = _split(base, address) if address else None
    if split is None or split[0] in ("", (urlsplit(base).hostname or "").lower()):
        return None
    return None if _is_known(base, split[0]) else split[0]


def _words(*values: str | None) -> str:
    return " ".join(v for v in values if v).casefold()


def _purpose(own: str, page: str, *, has_message: bool) -> Purpose | None:
    """What the form is for: its own words first, then the page it is on."""
    for purpose, pattern in (("quote", _QUOTE), ("booking", _BOOKING_WORDS)):
        if pattern.search(own):
            return purpose  # type: ignore[return-value]
    for purpose, pattern in (("quote", _QUOTE), ("booking", _BOOKING_WORDS)):
        if pattern.search(page):
            return purpose  # type: ignore[return-value]
    if has_message or _CONTACT.search(own) or _CONTACT.search(page):
        return "contact"
    return None


def _form_purpose(form: lxml_html.HtmlElement, page: str) -> Purpose | None:
    """None: not a way for a customer to reach the company (search, login, newsletter, ...)."""
    fields = form.xpath(".//input|.//textarea|.//select")
    types = [
        (f.get("type") or "text").lower() if f.tag == "input" else f.tag
        for f in fields
        if (f.get("type") or "").lower() not in ("hidden", "submit", "button")
    ]
    identity = _words(
        form.get("id"), form.get("class"), form.get("name"), form.get("action"), form.get("role")
    )
    field_words = _words(
        *(
            f.get(attribute)
            for f in fields
            for attribute in ("name", "placeholder", "aria-label", "value", "id")
        )
    )
    own = _words(identity, field_words, " ".join(form.text_content().split()))
    if (
        "password" in types
        or "search" in types
        or form.get("role") == "search"
        or _SEARCH.search(identity)
        or _OTHER_FORMS.search(identity)
        or _OTHER_FORMS.search(own)
        and "textarea" not in types
    ):
        return None
    reachable = (
        "textarea" in types
        or any(t in ("email", "tel") for t in types)
        or bool(re.search(r"e-?mail|sähköposti|sahkoposti|puhelin|phone", field_words))
    )
    if not reachable:
        return None
    if _NEWSLETTER.search(own) and "textarea" not in types:
        return None
    return _purpose(_purpose_words(form, identity), page, has_message="textarea" in types)


def _is_consent(text: str) -> bool:
    return bool(_MARKETING_CONSENT.search(_words(" ".join(text.split()))))


def _holds_consent(element: lxml_html.HtmlElement) -> bool:
    # a block with a field to type in is the form's own layout, not a consent line
    typed = ".//textarea|.//select|.//input[not(@type='checkbox') and not(@type='hidden')]"
    return not element.xpath(typed) and _is_consent(element.text_content())


def _purpose_words(form: lxml_html.HtmlElement, identity: str) -> str:
    """The words that may say what a form is for: what the visitor is shown or asked, without
    hidden fields and marketing consent. The checks that reject a form read everything."""
    shown = copy.deepcopy(form)
    consent = [e for e in shown.iterdescendants() if e.tag in _TEXT_BLOCKS and _holds_consent(e)]
    # only the innermost: an outer block can also hold the headings around the consent line
    outer = {a for e in consent for a in e.iterancestors()}
    for element in consent:
        if element not in outer:
            element.drop_tree()
    visible = [
        f
        for f in form.xpath(".//input|.//textarea|.//select")
        if (f.get("type") or "").lower() != "hidden"
    ]
    attributes = (
        f.get(attribute)
        for f in visible
        for attribute in ("name", "placeholder", "aria-label", "value", "id")
    )
    # consent text with no block of its own goes sentence by sentence
    sentences = re.split(r"(?<=[.!?])\s+", " ".join(shown.text_content().split()))
    return _words(identity, *(t for t in [*attributes, *sentences] if t and not _is_consent(t)))


def _template_forms(tree: lxml_html.HtmlElement) -> list[lxml_html.HtmlElement]:
    """Forms a script draws from markup kept in a template (`<script type="text/...">`), as
    some WordPress form plugins do. The parser sees such a template as plain text."""
    forms: list[lxml_html.HtmlElement] = []
    for script in tree.xpath("//script[starts-with(@type, 'text/')]"):
        kind = (script.get("type") or "").lower()
        code = script.text or ""
        if "javascript" in kind or "<form" not in code.lower():
            continue
        try:
            forms.extend(lxml_html.fromstring(f"<div>{code}</div>").iter("form"))
        except (ValueError, lxml_html.etree.ParserError):
            continue
    return forms


def detect(tree: lxml_html.HtmlElement, page_url: str, title: str) -> tuple[DetectedFeature, ...]:
    """Pure: the features visible in one page's HTML."""
    found: set[DetectedFeature] = set()
    page = _words(unquote(urlsplit(page_url).path).replace("_", "-"), title)
    # a form service says that there is a form; only the page can say what it is for
    page_purpose: Purpose = _purpose("", page, has_message=False) or "unknown"

    def add(
        kind: Kind,
        *,
        purpose: Purpose | None = None,
        vendor: str | None = None,
        certainty: Certainty = "detected",
    ) -> None:
        found.add(DetectedFeature(kind, page_url, purpose, vendor, certainty))

    unlisted_hosts: dict[str, bool] = {}  # host -> it is a chat as far as the page shows
    script_hosts: set[str] = set()

    for element in tree.xpath("//script|//iframe"):
        # data-src: consent tools hold a script back under this name until it is accepted
        for address in (element.get("src"), element.get("data-src")):
            if not address:
                continue
            if element.tag == "script" and (split := _split(page_url, address)):
                host, path = split
                script_hosts.add(host)
                if _third_party(page_url, host) and not _is_known(page_url, host):
                    named = _words(host, path, element.get("id"), element.get("class"))
                    unlisted_hosts[host] = unlisted_hosts.get(host, False) or bool(
                        _CHAT_FRAME.search(named)
                        or (_BOT.search(named) and not _ANTI_BOT.search(named))
                    )
            if vendor := _service(page_url, address, _CHAT):
                add("chat", vendor=vendor)
            if vendor := _booking(page_url, address, is_link=False):
                add("booking", vendor=vendor)
            if vendor := _service(page_url, address, _FORM_SERVICES):
                add("form", purpose=page_purpose, vendor=vendor)
        if element.tag == "script" and "json" not in (element.get("type") or "").lower():
            code = element.text or ""
            if _CREATES_SCRIPT.search(code):
                for host in {h.lower() for h in _ASSIGNED_SRC.findall(code)}:
                    if _third_party(page_url, host) and not _is_known(page_url, host):
                        unlisted_hosts[host] = True  # injected by the page's own code
            # some themes keep their link targets in a script, with escaped slashes
            if _MS_BOOKINGS.search(code.replace("\\/", "/")):
                add("booking", vendor="Microsoft Bookings")
            for vendor, snippet in _CHAT_SNIPPETS:
                if snippet in code:
                    add("chat", vendor=vendor)
            for vendor, snippet in _FORM_SNIPPETS:
                if snippet in code:
                    add("form", purpose=page_purpose, vendor=vendor)
    if _BOOKING_PAGE.search(page):
        for frame in tree.xpath("//iframe"):
            if host := _embedded_host(page_url, frame):
                add("booking", vendor=host, certainty="possible")
    ids = tree.xpath("//*/@id")
    for vendor, engine, prefix in _CHAT_CONTAINERS:
        if engine in script_hosts and any(i.startswith(prefix) for i in ids):
            add("chat", vendor=vendor)
            unlisted_hosts.pop(engine, None)
    if not any(f.kind == "chat" for f in found):
        if any(_unlisted_chat_frame(page_url, frame) for frame in tree.xpath("//iframe")):
            add("chat", vendor=UNKNOWN_VENDOR)
    has_chat = any(f.kind == "chat" for f in found)
    for host, may_be_chat in unlisted_hosts.items():
        if may_be_chat and not has_chat:
            add("chat", vendor=host, certainty="possible")
        elif not may_be_chat:
            add("script", vendor=host, certainty="possible")
    # a script we cannot name and a page that says "chat" somewhere in its markup
    if unlisted_hosts and not any(f.kind == "chat" for f in found) and _names_chat(tree):
        add("chat", vendor=UNKNOWN_VENDOR, certainty="possible")
    for link in tree.xpath("//a[@href]"):
        address = link.get("href")
        if _MS_BOOKINGS.match(address.strip()):
            add("booking", vendor="Microsoft Bookings")
            continue
        if host := _booking_host(page_url, address, " ".join(link.text_content().split())):
            add("booking", vendor=host, certainty="possible")
        elif host := _login_host(page_url, address):
            add("tool", vendor=host, certainty="possible")
        if vendor := _booking(page_url, address, is_link=True):
            add("booking", vendor=vendor)
        vendor = _service(page_url, address, _FORM_SERVICES)
        if vendor in _LINKABLE_FORMS:
            add("form", purpose=page_purpose, vendor=vendor)
    for form in [*tree.xpath("//form"), *_template_forms(tree)]:
        if purpose := _form_purpose(form, page):
            add("form", purpose=purpose)
    return tuple(sorted(found, key=_order))


def _order(f: DetectedFeature) -> tuple[str, str, str, int, str]:
    return (f.kind, f.purpose or "", f.vendor or "", len(f.page_url), f.page_url)


def merge(features: Iterable[DetectedFeature]) -> list[DetectedFeature]:
    """One entry per thing, whatever the number of pages it is on, with a stable address (the
    shortest): a footer form must not appear ten times."""
    kept: dict[tuple[str, str | None, str | None], DetectedFeature] = {}
    for f in sorted(features, key=_order):
        kept.setdefault((f.kind, f.purpose, f.vendor), f)
    merged = list(kept.values())
    if any(f.kind == "chat" and f.certainty == "detected" for f in merged):
        # another page has the chat that this one shows only as an unknown script
        merged = [f for f in merged if not (f.kind == "chat" and f.certainty == "possible")]
    if any(f.kind == "booking" and f.certainty == "detected" for f in merged):
        merged = [f for f in merged if not (f.kind == "booking" and f.certainty == "possible")]
    return merged


_PURPOSE_TEXT: dict[str, str] = {
    "quote": "for quote requests",
    "booking": "for bookings",
    "contact": "for contact requests",
}


def describe(feature: DetectedFeature) -> str | None:
    """One line for a "the company already has this" list. None for a form whose purpose is
    unknown (it says too little to rule anything out) and for every weaker signal."""
    if feature.certainty != "detected" or feature.kind in ("tool", "script"):
        return None
    if feature.kind == "chat":
        return f"A chat widget on the website ({feature.vendor})"
    if feature.kind == "booking":
        return f"Online booking ({feature.vendor})"
    purpose = _PURPOSE_TEXT.get(feature.purpose or "")
    if purpose is None:
        return None
    service = f" ({feature.vendor})" if feature.vendor else ""
    return f"A web form {purpose}{service}"
