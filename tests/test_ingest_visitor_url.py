"""Syntax rules for website addresses typed by anonymous visitors."""

import pytest

from core.ingest.errors import UnsafeUrl
from core.ingest.safety import MAX_VISITOR_URL_CHARS, parse_visitor_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("yritys.fi", "https://yritys.fi"),
        ("  www.Yritys.FI/palvelut  ", "https://www.yritys.fi/palvelut"),
        ("http://yritys.fi:80/x?a=1#frag", "http://yritys.fi/x?a=1"),
        ("https://yritys.fi./", "https://yritys.fi"),
        ("yritys-ä.fi", "https://xn--yritys--cxa.fi"),
    ],
)
def test_visitor_url_accepted_and_normalised(raw: str, expected: str) -> None:
    assert parse_visitor_url(raw).rstrip("/") == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://yritys.fi",
        "file:///etc/passwd",
        "https://user:pass@yritys.fi",
        "mailto:info@yritys.fi",
        "yritys.fi:8080",
        "https://yritys.fi:99999",
        "https://93.184.216.34/",
        "http://[2606:2800:220:1::1]/",
        "127.1",
        "0x7f.0.0.1",
        "2130706433",
        "localhost",
        "intranet",
        "printer.local",
        "db.internal",
        "router.home.arpa",
        "yritys..fi",
        "yritys .fi",
        "https://yritys.fi\\@evil.test",
        "https://yritys.fi/\r\nHost: evil.test",
        "https://yritys.fi/" + "a" * MAX_VISITOR_URL_CHARS,
    ],
)
def test_visitor_url_rejected(raw: str) -> None:
    with pytest.raises(UnsafeUrl):
        parse_visitor_url(raw)
