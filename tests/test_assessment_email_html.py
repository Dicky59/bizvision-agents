"""The HTML part of the report email and the reminder (A6 step 3).

It repeats the plain text's sentences and carries only fixed template text, the signature and the
links: nothing from the site, the model or the form.
"""

import re
from datetime import UTC, datetime
from html.parser import HTMLParser

import pytest

from core.notify.assessment import render_reminder_email, render_report_email
from core.notify.sender import EmailMessage
from core.tenants.config import EmailSignature, Lang

LINK = "https://a.test/r#TOKEN-abc_123"
UNSUB = "https://a.test/u#UNSUB-xyz_789"
AUDIT = "https://a.test/fi"
SIGNATURE = EmailSignature(name="Maija Esimerkki", company="Testi Oy", city="Helsinki")
LABELS = {"fi": "Avaa raportti", "en": "Open the report"}


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str, str | None]] = []
        self.hrefs: list[str] = []
        self.chunks: list[str] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self._in_title = tag == "title"
        for name, value in attrs:
            self.attrs.append((tag, name, value))
            if tag == "a" and name == "href" and value:
                self.hrefs.append(value)

    def handle_endtag(self, tag: str) -> None:
        self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        else:
            self.chunks.append(data)

    @property
    def text(self) -> str:
        return " ".join(" ".join(self.chunks).split())


def parse(html: str | None) -> Page:
    assert html
    page = Page()
    page.feed(html)
    return page


def report(language: Lang, link: str = LINK, signature: EmailSignature = SIGNATURE) -> EmailMessage:
    return render_report_email(
        to="x@example.com",
        language=language,
        link=link,
        works_until=datetime(2031, 3, 5, 12, tzinfo=UTC),
        signature=signature,
        reply_to="a@t.fi",
        idempotency_key="k",
    )


def reminder(language: Lang, link: str = LINK, unsub: str = UNSUB) -> EmailMessage:
    return render_reminder_email(
        to="x@example.com",
        language=language,
        link=link,
        audit_url=AUDIT,
        unsubscribe_link=unsub,
        signature=SIGNATURE,
        reply_to="a@t.fi",
        idempotency_key="k",
    )


def sentences(text: str, urls: tuple[str, ...]) -> list[str]:
    """The plain text's lines with the URLs and their lead-in colon removed."""
    out = []
    for line in text.splitlines():
        for url in urls:
            line = line.replace(url, "")
        line = line.strip().rstrip(":").strip()
        if line:
            out.append(line)
    return out


@pytest.mark.parametrize("language", ["fi", "en"])
@pytest.mark.parametrize("kind", ["report", "reminder"])
def test_both_parts_are_present_with_the_same_link(language: Lang, kind: str) -> None:
    mail = report(language) if kind == "report" else reminder(language)
    page = parse(mail.html)
    assert mail.text and mail.html
    assert page.hrefs[0] == LINK and LINK in mail.text
    assert page.text.count(LINK) == 1  # the full URL also shown as text, once
    assert LABELS[language] in page.text
    assert page.title == mail.subject
    assert ("html", "lang", language) in page.attrs
    assert mail.html.lstrip().lower().startswith("<!doctype html>")


@pytest.mark.parametrize("language", ["fi", "en"])
def test_the_reminder_html_has_all_three_links_as_in_the_text(language: Lang) -> None:
    mail = reminder(language)
    page = parse(mail.html)
    assert page.hrefs == [LINK, AUDIT, UNSUB]
    for url in page.hrefs:
        assert url in mail.text


@pytest.mark.parametrize("language", ["fi", "en"])
@pytest.mark.parametrize("kind", ["report", "reminder"])
def test_the_html_repeats_the_text_sentences_and_nothing_else(language: Lang, kind: str) -> None:
    mail = report(language) if kind == "report" else reminder(language)
    page = parse(mail.html)
    urls = (LINK, UNSUB, AUDIT)
    plain = sentences(mail.text, urls)
    # the greeting, the sentences and the signature are all in the HTML...
    for line in plain:
        # a line is a whole text line or, for the signature, joined by a line break
        assert line.split(": ")[0] in page.text or line in page.text, line
    # ...and the HTML has no words the plain text lacks (except the fixed labels)
    allowed = {w for line in plain for w in re.findall(r"\w+", line.lower())}
    allowed |= set(re.findall(r"\w+", LABELS[language].lower()))
    allowed |= set(
        re.findall(
            r"\w+", "Tai kopioi osoite selaimeen Or copy the address into your browser".lower()
        )
    )
    rest = re.sub(r"https?://\S+", " ", page.text)
    extra = {w for w in re.findall(r"\w+", rest.lower()) if w not in allowed}
    assert not extra, extra
    assert "NIMI" not in page.text and "sivu.test" not in page.text


@pytest.mark.parametrize("language", ["fi", "en"])
@pytest.mark.parametrize("kind", ["report", "reminder"])
def test_the_html_has_nothing_remote_nothing_active_and_only_inline_styles(
    language: Lang, kind: str
) -> None:
    mail = report(language) if kind == "report" else reminder(language)
    page = parse(mail.html)
    assert set(page.tags) <= {"html", "head", "meta", "title", "body", "p", "a", "br"}
    for tag, name, value in page.attrs:
        assert name in {"lang", "charset", "style", "href"}, (tag, name)
        if name == "href":
            assert tag == "a" and (value or "").startswith("https://")
    assert not re.search(r"url\(|@import|src=|<img|<script|<link|<style", mail.html or "", re.I)


@pytest.mark.parametrize("language", ["fi", "en"])
def test_the_plain_text_part_is_unchanged_by_the_html(language: Lang) -> None:
    mail = report(language)
    assert mail.text.startswith("Hei!\n\n" if language == "fi" else "Hello,\n\n")
    assert f": {LINK}\n" in mail.text and "<" not in mail.text


@pytest.mark.parametrize("language", ["fi", "en"])
def test_values_are_escaped_in_the_html_and_the_link_stays_identical(language: Lang) -> None:
    evil = 'https://a.test/r?x=1&y="><script>alert(1)</script>#tok'
    sig = EmailSignature(name="<b>Maija</b> & co", company='"Testi" <i>Oy</i>', city="")
    page_mail = report(language, link=evil, signature=sig)
    assert page_mail.html
    assert "<script" not in page_mail.html and "<b>" not in page_mail.html
    assert "<i>" not in page_mail.html and "&amp;" in page_mail.html
    page = parse(page_mail.html)
    assert page.hrefs == [evil]  # the parser unescapes: the same link as the text
    assert evil in page_mail.text
    assert "<b>Maija</b> & co" in page.text
    remind = reminder(language, link=evil, unsub=evil)
    assert remind.html and "<script" not in remind.html
    assert parse(remind.html).hrefs[0] == evil and parse(remind.html).hrefs[2] == evil
