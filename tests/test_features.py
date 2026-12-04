"""Forms, chat and booking widgets read from raw HTML. All pages here are invented."""

import pytest
from lxml import html as lxml_html

from core.ingest.features import UNKNOWN_VENDOR, DetectedFeature, describe, detect, merge

PAGE = "https://firma.test/sivu"


def found(body: str, url: str = PAGE, title: str = "Sivu") -> list[tuple[str, str]]:
    """(kind, purpose or vendor) of everything detected. Weaker signals have `weak()`."""
    return [
        (f.kind, f.purpose or f.vendor or "")
        for f in everything(body, url, title)
        if f.certainty == "detected"
    ]


def everything(body: str, url: str = PAGE, title: str = "Sivu") -> tuple[DetectedFeature, ...]:
    tree = lxml_html.fromstring(f"<html><head></head><body>{body}</body></html>")
    return detect(tree, url, title)


def weak(body: str, url: str = PAGE) -> list[tuple[str, str]]:
    """(kind, host) of the possible chats, tools and unrecognised scripts."""
    return [(f.kind, f.vendor or "") for f in everything(body, url) if f.certainty == "possible"]


@pytest.mark.parametrize(
    ("vendor", "html"),
    [
        ("Giosg", '<script src="https://service.giosg.com/live2/1"></script>'),
        ("Giosg", '<script>(function(){s.src="//service.giosg.com/live2/"+id})()</script>'),
        ("Ninchat", '<script src="https://ninchat.com/js/embed2.min.js"></script>'),
        ("Intercom", "<script>s.src='https://widget.intercom.io/widget/' + APP_ID;</script>"),
        ("Zendesk", '<script id="ze-snippet" src="https://static.zdassets.com/ekr/snippet.js?key=1">'
         "</script>"),
        ("Tidio", '<script src="//code.tidio.co/abc123.js" async></script>'),
        ("HubSpot", '<script src="//js-eu1.usemessages.com/conversations-embed.js"></script>'),
        ("LiveChat", '<script src="https://cdn.livechatinc.com/tracking.js"></script>'),
        ("Crisp", '<script>d.src="https://client.crisp.chat/l.js";</script>'),
        ("Drift", '<script src="https://js.driftt.com/include/1/abc.js"></script>'),
        ("Oiva", '<script type="module" src="https://app.oivasolutions.ai/assets/oiva-ai.js">'
         "</script>"),
        ("RevDash", '<iframe title="RevDash Chatbot" src="https://mf.revdot.ai/bot?mode=widget">'
         "</iframe>"),
        ("Leadoo", '<script async src="https://bot.leadoo.com/bot/dynamic.js?company=x"></script>'),
        # held back by a consent tool until the visitor accepts
        ("Tidio", '<script type="text/plain" data-src="https://code.tidio.co/x.js"></script>'),
    ],
)  # fmt: skip
def test_chat_widgets(vendor: str, html: str) -> None:
    assert found(html) == [("chat", vendor)]


@pytest.mark.parametrize(
    "html",
    [
        # a privacy notice naming its processors
        "<p>Käytämme Intercom- ja Giosg-chatia (widget.intercom.io, service.giosg.com).</p>",
        '<a href="https://www.giosg.com/">Giosg</a>',
        '<a href="https://www.tidio.com/privacy">Tidio</a>',
        # a consent tool's list of vendors is data, not a loader
        '<script type="application/json">{"vendor":"service.giosg.com"}</script>',
        # HubSpot's general script loads chat only if the account has it
        '<script src="https://js-eu1.hs-scripts.com/123.js"></script>',
        '<script src="https://notgiosg.com.evil.test/x.js"></script>',
        '<script src="http://[broken"></script>',
    ],
)
def test_mentions_are_not_widgets(html: str) -> None:
    assert found(html) == []


@pytest.mark.parametrize(
    ("vendor", "html"),
    [
        ("Calendly", '<script src="https://assets.calendly.com/assets/external/widget.js">'
         "</script>"),
        ("Calendly", '<a href="https://calendly.com/firma/30min">Varaa</a>'),
        ("Cal.com", '<script src="https://app.cal.com/embed/embed.js"></script>'),
        ("Cal.com", '<a href="https://cal.com/firma">Book</a>'),
        ("Timma", '<a href="https://varaa.timma.fi/firma">Varaa aika</a>'),
        ("Timma", '<iframe src="https://varaa.timma.fi/firma"></iframe>'),
        ("Varaa.com", '<a href="https://varaa.com/firma">Varaa aika</a>'),
    ],
)  # fmt: skip
def test_booking_widgets_and_links(vendor: str, html: str) -> None:
    assert found(html) == [("booking", vendor)]


@pytest.mark.parametrize(
    "address",
    ["https://calendly.com/", "https://www.timma.fi", "https://cal.com/blog/best-tools"],
)
def test_a_vendors_own_pages_are_not_a_booking_page(address: str) -> None:
    assert found(f'<a href="{address}">x</a>') == []


def form(inner: str, attributes: str = "") -> str:
    return f"<form {attributes}>{inner}</form>"


EMAIL = '<input type="email" name="email">'
MESSAGE = '<textarea name="viesti"></textarea>'


@pytest.mark.parametrize(
    ("purpose", "html"),
    [
        ("quote", form(EMAIL + "<button>Pyydä tarjous</button>")),
        ("quote", form(EMAIL + MESSAGE, 'action="/laheta-tarjouspyynto"')),
        ("quote", form(EMAIL + "<button>Request a quote</button>")),
        ("booking", form(EMAIL + "<h3>Ajanvaraus</h3>")),
        ("booking", form('<input type="tel" name="puhelin"><button>Varaa aika</button>')),
        ("contact", form(EMAIL + MESSAGE + "<button>Lähetä</button>")),
        ("contact", form('<input type="tel"><button>Jätä soittopyyntö</button>')),
        ("contact", form('<input type="text" name="sahkoposti"><p>Ota yhteyttä</p>')),
        ("contact", form(EMAIL + MESSAGE + "<p>Hyväksyn evästeet ja tietosuojan</p>")),
    ],
)
def test_form_purposes(purpose: str, html: str) -> None:
    assert found(html) == [("form", purpose)]


@pytest.mark.parametrize(
    "extra",
    [
        # the shape that was misread: a visible consent line and its copy in a hidden field
        '<div><input type="checkbox" value="Sähköpostitse">'
        "<span>Meille saa myöhemmin lähettää tarjouksia ja uutisia.</span></div>"
        '<input type="hidden" name="label-5" value="Meille saa lähettää tarjouksia.">',
        # a link inside the sentence
        '<label><input type="checkbox"> Haluan saada <a href="/x">uutisia</a> '
        "ja tarjouksia</label>",
        # no element of its own
        '<input type="checkbox">Minulle saa lähettää tarjouksia.',
        '<input type="checkbox" value="Haluan vastaanottaa tarjouksia sähköpostiini">',
        "<p>You may send me offers and marketing emails.</p>",
        '<input type="hidden" name="subject" value="Tarjouspyyntö">',
        '<input type="hidden" name="booking_ref">',
    ],
)
def test_consent_text_and_hidden_fields_do_not_decide_the_purpose(extra: str) -> None:
    html = form(EMAIL + MESSAGE + extra + "<button>Lähetä</button>")
    assert found(html) == [("form", "contact")]


@pytest.mark.parametrize(
    "inner",
    [
        # the words around a consent line still count
        "<div><h3>Pyydä tarjous</h3><p>Minulle saa lähettää tarjouksia.</p></div>",
        '<label><input type="checkbox" name="aihe" value="Haluan tarjouksen"> Tarjous</label>',
        "<div><p>Pyydä tarjous. Minulle saa lähettää tarjouksia.</p></div><h4>Tarjouspyyntö</h4>",
    ],
)
def test_a_quote_form_with_a_consent_line_is_still_a_quote_form(inner: str) -> None:
    assert found(form(EMAIL + MESSAGE + inner)) == [("form", "quote")]


def test_a_newsletter_form_named_only_in_its_consent_is_still_not_a_contact_form() -> None:
    inner = EMAIL + "<label><input type='checkbox'> Haluan saada uutiskirjeen</label>"
    assert found(form(inner)) == []


def test_a_form_drawn_from_a_script_template_is_found() -> None:
    """As an Elementor form plugin does: no <form> element until a script has run."""
    template = (
        '<script type="text/mf" class="mf-template">return html` <form className="f" '
        'onSubmit=${ send }> <input type="email" name="mf-email" /> '
        '<textarea name="mf-message" placeholder="${ t(`Viesti`) }"></textarea> '
        "<button>Lähetä</button> </form>`</script>"
    )
    assert found(template) == [("form", "contact")]


def test_form_markup_inside_javascript_is_not_a_form() -> None:
    code = "var x = '<form><textarea></textarea></form>';"
    for kind in ("", ' type="text/javascript"', ' type="application/json"'):
        assert found(f"<script{kind}>{code}</script>") == []


def test_the_page_says_what_a_generic_form_is_for() -> None:
    generic = form(EMAIL + MESSAGE + "<button>Lähetä</button>")
    assert found(generic, "https://firma.test/pyyda-tarjous") == [("form", "quote")]
    assert found(generic, title="Ajanvaraus") == [("form", "booking")]
    # but the form's own words win over the page's
    assert found(form(EMAIL + "Varaa aika"), "https://firma.test/tarjous") == [("form", "booking")]


@pytest.mark.parametrize(
    "html",
    [
        form('<input type="search" name="q">'),
        form('<input type="text" name="s">', 'role="search"'),
        form(EMAIL + '<input type="text">', 'class="searchform"'),
        form(EMAIL + '<input type="password">'),
        form(EMAIL + "<button>Tilaa uutiskirje</button>"),
        form(EMAIL + "<button>Subscribe</button>"),
        form(EMAIL + MESSAGE, 'id="commentform"'),
        form(EMAIL, 'class="cookie-consent"'),
        form(EMAIL + MESSAGE, 'class="job-application"'),
        form('<input type="text" name="maara"><button>Laske tarjous</button>'),  # a calculator
        form(EMAIL + "<button>OK</button>"),  # an address field says nothing by itself
    ],
)
def test_forms_that_are_not_a_way_to_reach_the_company(html: str) -> None:
    assert found(html) == []


@pytest.mark.parametrize(
    ("vendor", "html"),
    [
        ("HubSpot Forms", '<script src="//js-eu1.hsforms.net/forms/embed/v2.js"></script>'),
        ("HubSpot Forms", "<script>hbspt.forms.create({portalId: '1'})</script>"),
        ("Google Forms", '<iframe src="https://docs.google.com/forms/d/e/x/viewform"></iframe>'),
        ("Google Forms", '<a href="https://forms.gle/abc">Lomake</a>'),
        ("Typeform", '<script src="//embed.typeform.com/next/embed.js"></script>'),
        ("Jotform", '<iframe src="https://form.jotform.com/123"></iframe>'),
        ("Microsoft Forms", '<a href="https://forms.office.com/e/abc">Lomake</a>'),
    ],
)
def test_embedded_form_services(vendor: str, html: str) -> None:
    tree = lxml_html.fromstring(f"<html><body>{html}</body></html>")
    (feature,) = detect(tree, "https://firma.test/pyyda-tarjous", "")
    assert (feature.kind, feature.purpose, feature.vendor) == ("form", "quote", vendor)
    (plain,) = detect(tree, PAGE, "Sivu")
    assert plain.purpose == "unknown" and describe(plain) is None


def test_hubspots_newer_form_embed_is_found_in_its_inline_script() -> None:
    inline = "<script>((u='https://js-eu1.hsforms.net/forms/embed/1.js')=>{})()</script>"
    assert found(inline, "https://firma.test/pyyda-tarjous") == [("form", "quote")]


@pytest.mark.parametrize(
    "attributes", ['title="Firma Chat"', 'id="oma-chat"', 'title="AI chatbot"', 'id="livechat"']
)
def test_a_third_party_chat_frame_of_an_unlisted_vendor(attributes: str) -> None:
    html = f'<iframe {attributes} src="https://bot.vendor.test/w"></iframe>'
    assert found(html) == [("chat", "unrecognised vendor")]


@pytest.mark.parametrize(
    "html",
    [
        '<iframe title="Esittelyvideo" src="https://video.test/v"></iframe>',
        '<iframe title="Chateau tour" src="https://video.test/v"></iframe>',
        '<iframe title="Chat" src="/oma-sivu"></iframe>',  # the site's own page
        '<iframe title="Chat"></iframe>',
    ],
)
def test_other_frames_are_not_chat(html: str) -> None:
    assert found(html) == []


def test_a_listed_vendor_is_not_reported_twice() -> None:
    html = '<iframe title="Chat" src="https://app.oivasolutions.ai/oiva-chat?t=x"></iframe>'
    assert found(html) == [("chat", "Oiva")]


def test_a_document_on_google_is_not_a_form() -> None:
    assert found('<iframe src="https://docs.google.com/document/d/x"></iframe>') == []


def test_merge_keeps_one_entry_per_thing_with_the_shortest_address() -> None:
    repeated = [
        DetectedFeature("form", f"https://firma.test{path}", "contact")
        for path in ("/palvelut/pitka", "/a", "/palvelut")
    ]
    chat = DetectedFeature("chat", "https://firma.test/b", vendor="Giosg")
    assert merge([*repeated, chat]) == [chat, repeated[1]]
    assert merge(reversed([*repeated, chat])) == [chat, repeated[1]]


def test_descriptions_carry_no_site_text() -> None:
    assert describe(DetectedFeature("form", PAGE, "quote")) == "A web form for quote requests"
    assert describe(DetectedFeature("chat", PAGE, vendor="Giosg")) == (
        "A chat widget on the website (Giosg)"
    )


# ------------------------------------------------ weaker signals: not a list of vendors

LOADER = (
    "<script>(function() { var sc = document.createElement('script'); sc.async = true;"
    " sc.src = 'https://chat.vendor.test'; sc.src += '/code/firma/abc';"
    " document.head.appendChild(sc); })();</script>"
)


def test_a_vendor_found_on_a_live_site_is_listed() -> None:
    inline = "<script>sc.src = 'https://zefzhat-eu.appspot.com'; sc.src += '/code/x/y';</script>"
    assert found(inline) == [("chat", "Zefzhat")] and weak(inline) == []


def test_a_script_that_the_page_injects_from_an_unlisted_host_is_a_possible_chat() -> None:
    assert weak(LOADER) == [("chat", "chat.vendor.test")]
    assert found(LOADER) == []  # not a claim that the company has one
    (feature,) = everything(LOADER)
    assert feature.certainty == "possible" and describe(feature) is None


def test_the_injected_host_need_not_name_a_chat() -> None:
    assert weak(LOADER.replace("chat.vendor", "zefzhat-eu.vendor")) == [
        ("chat", "zefzhat-eu.vendor.test")
    ]


def test_a_plain_script_is_a_possible_chat_only_if_its_address_says_so() -> None:
    assert weak('<script src="https://livechat.vendor.test/w.js"></script>') == [
        ("chat", "livechat.vendor.test")
    ]
    assert weak('<script src="https://widgets.vendor.test/w.js"></script>') == [
        ("script", "widgets.vendor.test")
    ]


@pytest.mark.parametrize(
    "html",
    [
        # analytics and tag managers inject scripts too
        "<script>var j = d.createElement('script'); j.src = 'https://www.googletagmanager.com/gtm.js';"
        "</script>",
        '<script src="https://static.hotjar.com/c/hotjar-1.js"></script>',
        '<script src="/assets/app.js"></script>',  # the site's own
        '<script src="https://cdn.firma.test/app.js"></script>',  # its own subdomain
        "<script>var j = document.createElement('script'); j.src = '/local.js';</script>",
        # a known chat vendor is a detected chat, not a possible one
        "<script>var s = document.createElement('script'); s.src = 'https://code.tidio.co/x.js';"
        "</script>",
    ],
)
def test_known_services_and_own_scripts_are_not_flagged(html: str) -> None:
    assert weak(html) == []


def test_a_possible_chat_gives_way_to_a_detected_one() -> None:
    both = LOADER + '<script src="https://code.tidio.co/x.js"></script>'
    assert found(both) == [("chat", "Tidio")] and weak(both) == []
    on_other_page = detect(lxml_html.fromstring(f"<body>{LOADER}</body>"), PAGE, "Sivu")
    elsewhere = detect(
        lxml_html.fromstring('<body><script src="//code.tidio.co/x.js"></script></body>'),
        PAGE + "2",
        "Sivu",
    )
    assert [(f.vendor, f.certainty) for f in merge([*on_other_page, *elsewhere])] == [
        ("Tidio", "detected")
    ]


@pytest.mark.parametrize(
    ("href", "host"),
    [
        ("https://app.homerun.test/login", "app.homerun.test"),
        ("https://app.vendor.test/", "app.vendor.test"),
        ("https://portal.vendor.test/kirjaudu", "portal.vendor.test"),
        ("//work.vendor.test/signin?next=/", "work.vendor.test"),
    ],
)
def test_a_link_to_another_companys_app_login_is_a_possible_tool(href: str, host: str) -> None:
    html = f'<footer><a href="{href}">Kirjaudu</a></footer>'
    assert weak(html) == [("tool", host)] and found(html) == []
    assert describe(everything(html)[0]) is None


@pytest.mark.parametrize(
    "href",
    [
        "/kirjaudu",  # the site's own login
        "https://app.firma.test/login",  # its own subdomain
        "https://www.facebook.com/login",
        "https://www.vendor.test/blog/login-tips",
        "https://www.vendor.test/",
        "mailto:app.login@vendor.test",
        "tel:+358401234567",
    ],
)
def test_other_links_are_not_tools(href: str) -> None:
    assert weak(f'<a href="{href}">x</a>') == []


def test_unrecognised_script_hosts_are_listed_for_the_owner_but_never_described() -> None:
    html = '<script src="https://a.vendor.test/x.js"></script><script src="/own.js"></script>'
    (feature,) = everything(html)
    assert (feature.kind, feature.vendor) == ("script", "a.vendor.test")
    assert describe(feature) is None


def test_an_address_written_in_such_a_script_is_not_one_it_loads() -> None:
    inline = (
        "<script>var s = document.createElement('script'); s.src = '/own.js';"
        " var credit = 'https://www.vendor.test/powered-by'; var l = {href: '//other.test/x'};"
        "</script>"
    )
    assert weak(inline) == []


def test_an_address_given_as_a_property_is_one_it_loads() -> None:
    inline = (
        "<script>var s = document.createElement('script');"
        " s.setup({src: '//w.vendor.test/a.js'});</script>"
    )
    assert weak(inline) == [("chat", "w.vendor.test")]


@pytest.mark.parametrize(
    "address",
    [
        "https://widgets.vendor.test/bot/loader.js",
        "https://widgets.vendor.test/chatbot.js",
        "https://chatbot.vendor.test/w.js",
        "https://bot.vendor.test/w.js",
    ],
)
def test_a_script_whose_address_names_a_bot_is_a_possible_chat(address: str) -> None:
    host = address.split("/")[2]
    assert weak(f'<script src="{address}"></script>') == [("chat", host)]
    assert found(f'<script src="{address}"></script>') == []


@pytest.mark.parametrize(
    "address",
    [
        "https://robot.vendor.test/w.js",  # a word of its own
        "https://videobot.vendor.test/embed/x.mjs",  # other words that end in bot
        "https://widgets.vendor.test/salesbot.js",
        "https://widgets.vendor.test/both.js",
        "https://bottom.vendor.test/w.js",
        "https://widgets.vendor.test/robots.js",
    ],
)
def test_words_that_merely_contain_bot_are_not_chats(address: str) -> None:
    host = address.split("/")[2]
    assert weak(f'<script src="{address}"></script>') == [("script", host)]


def test_a_script_that_keeps_bots_out_is_not_a_chat() -> None:
    html = (
        '<script id="ct_bot_detector-js" src="https://fd.vendor.test/ct-bot-detector.js"></script>'
    )
    assert weak(html) == [("script", "fd.vendor.test")]
    assert weak('<script src="https://x.vendor.test/antibot/guard.js"></script>') == [
        ("script", "x.vendor.test")
    ]


def test_an_interactive_video_widget_is_neither_a_chat_nor_listed_for_review() -> None:
    html = '<script type="module" src="https://videobot.com/embed/videobot.mjs"></script>'
    assert weak(html) == [] and found(html) == []


GROWEO = '<script src="https://engine.groweo.com/groweoApp/groweoApp.js"></script>'


def test_a_groweo_chat_needs_its_container_and_not_only_the_engine() -> None:
    chat = everything(f'<div id="gw-inpage-chat"></div>{GROWEO}')
    assert [(f.kind, f.vendor, f.certainty) for f in chat] == [("chat", "Groweo", "detected")]
    assert weak(GROWEO) == [("script", "engine.groweo.com")]


@pytest.mark.parametrize("marker", ['<div id="smart-chat"></div>', "<!-- Acme Smart Chat -->"])
def test_an_unknown_script_on_a_page_that_names_a_chat_is_a_possible_chat(marker: str) -> None:
    script = '<script src="https://w.vendor.test/a.js"></script>'
    assert ("chat", UNKNOWN_VENDOR) in weak(marker + script)
    assert all(kind != "chat" for kind, _ in weak(script))
    assert weak(marker) == []


@pytest.mark.parametrize(
    "link",
    [
        '<a href="https://booking.vendor.test/x">Aika</a>',
        '<a href="https://vendor.test/ajanvaraus/x">Aika</a>',
        '<a href="https://vendor.test/x"><span>Varaa aika</span></a>',
    ],
)
def test_a_link_to_an_unlisted_booking_provider_is_a_possible_booking(link: str) -> None:
    (feature,) = everything(link)
    assert (feature.kind, feature.certainty) == ("booking", "possible")
    assert describe(feature) is None


@pytest.mark.parametrize(
    "link",
    [
        '<a href="/ajanvaraus">Varaa aika</a>',  # the company's own page
        '<a href="https://www.booking.com/x">Hotelli</a>',
        '<a href="https://booking.com/x">Hotelli</a>',
        '<a href="https://www.facebook.com/x">Varaa aika</a>',
        '<a href="mailto:a@vendor.test">Varaa aika</a>',
    ],
)
def test_links_that_are_not_somebody_elses_booking_page(link: str) -> None:
    assert [f for f in everything(link) if f.kind == "booking"] == []


def test_a_listed_booking_vendor_is_detected() -> None:
    features = everything('<a href="https://booking.assiscare.com/x/appointment">Varaa</a>')
    assert [(f.kind, f.vendor, f.certainty) for f in features] == [
        ("booking", "Assiscare", "detected")
    ]


@pytest.mark.parametrize(
    "html",
    [
        '<a href="https://outlook.office.com/book/aika@firma.fi/?x">Varaa</a>',
        r'<script>d = [{"url":"https:\/\/outlook.office.com\/book\/aika@firma.fi\/"}];</script>',
    ],
)
def test_microsoft_bookings_is_found_in_a_link_or_in_a_themes_script(html: str) -> None:
    assert ("booking", "Microsoft Bookings") in found(html)


def test_outlook_itself_is_not_booking() -> None:
    html = '<a href="https://outlook.office.com/mail/">Posti</a>'
    assert not [f for f in everything(html) if f.kind == "booking"]


@pytest.mark.parametrize("attribute", ["src", "data-src"])
def test_a_frame_on_a_booking_page_is_a_possible_booking(attribute: str) -> None:
    html = f'<iframe {attribute}="https://oma.firma.fi/embed"></iframe>'
    on_booking_page = weak(html, "https://www.firma.fi/yhteys/ajanvaraus/")
    assert ("booking", "oma.firma.fi") in on_booking_page
    assert ("booking", "oma.firma.fi") not in weak(html, "https://www.firma.fi/tuotteet/")


def test_a_map_on_a_booking_page_is_not_booking() -> None:
    html = '<iframe src="https://www.google.com/maps/embed?x"></iframe>'
    assert not weak(html, "https://www.firma.fi/ajanvaraus/")
