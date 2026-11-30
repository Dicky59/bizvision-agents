"""SSRF guard for everything that fetches user- or tenant-supplied URLs.

Rules: http/https only; the host must resolve only to public addresses (no private, loopback,
link-local, multicast, reserved, unspecified; IPv4-mapped IPv6 is unwrapped first); every
redirect hop is re-validated; at most 5 redirects; response bodies are capped at 5 MB.

`validate_url` alone does not stop DNS rebinding (the client resolves again when it connects).
`core.ingest.pinned` closes that by connecting only to validated addresses, so every client that
fetches untrusted URLs must use it (`crawler.make_client` does). See ADR-011.

URLs typed by anonymous visitors get the stricter `parse_visitor_url` on top.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from core.ingest.errors import FetchError, ResponseTooLarge, TooManyRedirects, UnsafeUrl

MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# NAT64 prefixes embed an IPv4 address (possibly a private one) in a "global" IPv6 address.
_NAT64_NETWORKS = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))

VISITOR_PORTS = frozenset({80, 443})
MAX_VISITOR_URL_CHARS = 500
_INTERNAL_SUFFIXES = (".local", ".internal", ".localhost", ".localdomain", ".lan", ".home.arpa")

Resolver = Callable[[str], Awaitable[list[str]]]


async def system_resolver(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as e:  # UnicodeError: e.g. an over-long DNS label
        raise FetchError(f"cannot resolve host {host!r}") from e
    return sorted({str(info[4][0]) for info in infos})


def is_public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])  # drop IPv6 zone id
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if any(ip in network for network in _NAT64_NETWORKS):
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


async def validate_url(url: str, resolver: Resolver = system_resolver) -> None:
    """Raise UnsafeUrl unless url is http(s) and its host resolves only to public IPs."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeUrl(f"scheme not allowed: {parts.scheme!r}")
    host = parts.hostname
    if not host:
        raise UnsafeUrl("URL has no host")
    await resolve_public_addresses(host, resolver)


async def resolve_public_addresses(host: str, resolver: Resolver = system_resolver) -> list[str]:
    """The addresses of `host`; raises UnsafeUrl unless there is at least one and all are public."""
    try:  # IP literal: check directly, no DNS
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        addresses = await resolver(host)
    if not addresses:
        raise UnsafeUrl(f"host {host!r} did not resolve")
    for addr in addresses:
        if not is_public_ip(addr):
            raise UnsafeUrl(f"host {host!r} resolves to a non-public address")
    return addresses


def parse_visitor_url(raw: str) -> str:
    """Syntax rules for a website address typed by an anonymous visitor. Returns it with a
    scheme (https if missing) and an ASCII (punycode) host. No DNS: the SSRF guard still applies.
    Error messages do not repeat the input, which may contain personal data."""
    text = raw.strip()
    if not text or len(text) > MAX_VISITOR_URL_CHARS:
        raise UnsafeUrl("URL is empty or too long")
    if any(c.isspace() or not c.isprintable() or c == "\\" for c in text):
        raise UnsafeUrl("URL contains whitespace, control characters or backslashes")
    if "://" not in text:
        text = f"https://{text}"
    try:
        parts = urlsplit(text)
        port = parts.port
        url = httpx.URL(text)
        host = url.raw_host.decode("ascii").rstrip(".").lower()
    except (ValueError, httpx.InvalidURL) as e:
        raise UnsafeUrl("URL cannot be parsed") from e
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeUrl("only http and https are allowed")
    if "@" in parts.netloc:
        raise UnsafeUrl("credentials in the URL are not allowed")
    if port is not None and port not in VISITOR_PORTS:
        raise UnsafeUrl("only ports 80 and 443 are allowed")
    if ":" in host:
        raise UnsafeUrl("IP addresses are not allowed")
    labels = host.split(".")
    if len(labels) < 2 or not all(labels):
        raise UnsafeUrl("not a public domain name")
    # A real top-level domain starts with a letter; this also rejects 127.1 and 0x7f.0.0.1.
    if not labels[-1][0].isalpha():
        raise UnsafeUrl("IP addresses are not allowed")
    if host.endswith(_INTERNAL_SUFFIXES):
        raise UnsafeUrl("internal host names are not allowed")
    return str(url.copy_with(host=host, fragment=None))


async def safe_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    resolver: Resolver = system_resolver,
    max_bytes: int = MAX_RESPONSE_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    headers: dict[str, str] | None = None,
) -> tuple[httpx.Response, bytes]:
    """GET with redirects followed manually (each hop validated) and a streamed size cap.

    The client must be created with follow_redirects=False (the default). Returns the final
    response (headers/status/url; body already consumed) and its body bytes.
    """
    current = url
    for _ in range(max_redirects + 1):
        await validate_url(current, resolver)
        async with client.stream("GET", current, headers=headers) as resp:
            if resp.status_code in _REDIRECT_STATUSES:
                location = resp.headers.get("location")
                if not location:
                    raise FetchError(f"redirect without Location from {current}")
                current = urljoin(str(resp.url), location)
                continue
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ResponseTooLarge(f"{current} declares {declared} bytes")
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise ResponseTooLarge(f"{current} exceeds {max_bytes} bytes")
            return resp, bytes(body)
    raise TooManyRedirects(f"more than {max_redirects} redirects from {url}")
