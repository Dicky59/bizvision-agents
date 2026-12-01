"""What a page's raw HTML shows the company already has: forms, chat and online booking.

Text extraction loses all of these, so they are read from the HTML before it. Only addresses and
loader snippets count, never page prose: privacy notices name vendors they merely mention.

A limit that matters: a widget injected by a tag manager or by the site's own scripts is not in
the HTML. **Finding nothing proves nothing.** HubSpot's general script (`hs-scripts.com`) loads
chat only if the account has it, so it is not counted as chat.

Vendor addresses checked against vendor docs or live deployments on 2026-11-30, except
Varaa.com, for which no documentation was found: it is matched by its domain alone. Oiva and
RevDash were added from live sites that the first list missed.
"""

import copy
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote, urljoin, urlsplit

from lxml import html as lxml_html

Kind = Literal["form", "chat", "booking"]
Purpose = Literal["quote", "booking", "contact", "unknown"]


@dataclass(frozen=True)
class DetectedFeature:
    """`purpose` is set for forms, `vendor` for chat, booking and embedded form services.
    No text of the site is carried: only these fixed values and the page's address."""

    kind: Kind
    page_url: str
    purpose: Purpose | None = None
    vendor: str | None = None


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
)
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
)
# for vendors not listed: a frame from elsewhere that calls itself a chat
_CHAT_FRAME = re.compile(r"(?<![a-z])(?:live[\s_-]?)?chat(?:bot)?(?![a-z])")
UNKNOWN_VENDOR = "unrecognised vendor"
_BOOKING: tuple[tuple[str, str], ...] = (
    ("Calendly", "calendly.com"),
    ("Cal.com", "cal.com"),
    ("Timma", "timma.fi"),
    ("Varaa.com", "varaa.com"),
)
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

    def add(kind: Kind, *, purpose: Purpose | None = None, vendor: str | None = None) -> None:
        found.add(DetectedFeature(kind, page_url, purpose, vendor))

    for element in tree.xpath("//script|//iframe"):
        # data-src: consent tools hold a script back under this name until it is accepted
        for address in (element.get("src"), element.get("data-src")):
            if not address:
                continue
            if vendor := _service(page_url, address, _CHAT):
                add("chat", vendor=vendor)
            if vendor := _booking(page_url, address, is_link=False):
                add("booking", vendor=vendor)
            if vendor := _service(page_url, address, _FORM_SERVICES):
                add("form", purpose=page_purpose, vendor=vendor)
        if element.tag == "script" and "json" not in (element.get("type") or "").lower():
            code = element.text or ""
            for vendor, snippet in _CHAT_SNIPPETS:
                if snippet in code:
                    add("chat", vendor=vendor)
            for vendor, snippet in _FORM_SNIPPETS:
                if snippet in code:
                    add("form", purpose=page_purpose, vendor=vendor)
    if not any(f.kind == "chat" for f in found):
        if any(_unlisted_chat_frame(page_url, frame) for frame in tree.xpath("//iframe")):
            add("chat", vendor=UNKNOWN_VENDOR)
    for address in tree.xpath("//a/@href"):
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
    return list(kept.values())


_PURPOSE_TEXT: dict[str, str] = {
    "quote": "for quote requests",
    "booking": "for bookings",
    "contact": "for contact requests",
}


def describe(feature: DetectedFeature) -> str | None:
    """One line for a "the company already has this" list. None for a form whose purpose is
    unknown: it says too little to rule anything out."""
    if feature.kind == "chat":
        return f"A chat widget on the website ({feature.vendor})"
    if feature.kind == "booking":
        return f"Online booking ({feature.vendor})"
    purpose = _PURPOSE_TEXT.get(feature.purpose or "")
    if purpose is None:
        return None
    service = f" ({feature.vendor})" if feature.vendor else ""
    return f"A web form {purpose}{service}"
