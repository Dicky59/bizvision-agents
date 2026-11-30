"""DNS-rebinding protection: resolve, validate and connect happen in one step."""

# The `timeout` parameters are dictated by the httpcore network interfaces.
# ruff: noqa: ASYNC109
from collections.abc import Iterable

import httpcore
import httpx
import pytest

from core.ingest.crawler import make_client
from core.ingest.errors import FetchError, UnsafeUrl
from core.ingest.pinned import PinnedBackend, PinnedTransport
from core.ingest.safety import VISITOR_PORTS, safe_get

PUBLIC = "93.184.216.34"
PRIVATE = "169.254.169.254"


class FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, net: "FakeNetwork", response: bytes) -> None:
        self._net = net
        self._chunks = [response]

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._net.written.extend(buffer)

    async def aclose(self) -> None:
        pass

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):  # type: ignore[no-untyped-def]
        self._net.tls_names.append(server_hostname)
        self._net.verify_modes.append((ssl_context.check_hostname, ssl_context.verify_mode.name))
        return self

    def get_extra_info(self, info: str):  # type: ignore[no-untyped-def]
        return None


class FakeNetwork(httpcore.AsyncNetworkBackend):
    """Records every TCP target; each connection serves the next canned response."""

    def __init__(self, *responses: bytes, refuse: Iterable[str] = ()) -> None:
        self.responses = list(responses) or [ok()]
        self.refuse = set(refuse)
        self.connects: list[tuple[str, int]] = []
        self.tls_names: list[str | None] = []
        self.verify_modes: list[tuple[bool, str]] = []
        self.written = bytearray()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):  # type: ignore[no-untyped-def]
        self.connects.append((host, port))
        if host in self.refuse:
            raise httpcore.ConnectError("refused")
        return FakeStream(self, self.responses.pop(0))


def ok(body: bytes = b"hello") -> bytes:
    head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    return head.encode() + body


def redirect(location: str) -> bytes:
    return (
        f"HTTP/1.1 302 Found\r\nLocation: {location}\r\nContent-Length: 0\r\n"
        "Connection: close\r\n\r\n"
    ).encode()


def sequence(*answers: list[str]):
    """A resolver that answers differently on each call (the last answer repeats)."""
    remaining = list(answers)

    async def resolve(host: str) -> list[str]:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return resolve


def client_for(resolver, net: FakeNetwork, **kw: object) -> httpx.AsyncClient:
    transport = PinnedTransport(resolver, inner=net, **kw)  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=transport, follow_redirects=False)


async def test_connects_to_the_validated_ip_and_keeps_the_hostname_for_tls_and_host() -> None:
    net = FakeNetwork(ok())
    resolver = sequence([PUBLIC])
    async with client_for(resolver, net) as c:
        _, body = await safe_get(c, "https://example.com/", resolver=resolver)
    assert body == b"hello"
    assert net.connects == [(PUBLIC, 443)]
    assert net.tls_names == ["example.com"]
    assert net.verify_modes == [(True, "CERT_REQUIRED")]
    assert b"Host: example.com\r\n" in net.written


async def test_rebinding_to_a_private_address_never_connects() -> None:
    net = FakeNetwork()
    # public while safe_get validates the URL, private when the connection is made
    resolver = sequence([PUBLIC], [PRIVATE])
    async with client_for(resolver, net) as c:
        with pytest.raises(UnsafeUrl):
            await safe_get(c, "https://rebind.test/", resolver=resolver)
    assert net.connects == []


async def test_mixed_public_and_private_answers_never_connect() -> None:
    net = FakeNetwork()
    async with client_for(sequence([PUBLIC, "127.0.0.1"]), net) as c:
        with pytest.raises(UnsafeUrl):
            await c.get("https://mixed.test/")
    assert net.connects == []


async def test_rebinding_on_a_redirect_hop_is_blocked() -> None:
    net = FakeNetwork(redirect("https://second.test/"))
    resolver = sequence([PUBLIC], [PUBLIC], [PUBLIC], [PRIVATE])
    async with client_for(resolver, net) as c:
        with pytest.raises(UnsafeUrl):
            await safe_get(c, "https://first.test/", resolver=resolver)
    assert net.connects == [(PUBLIC, 443)]


async def test_next_address_is_tried_ipv4_first() -> None:
    v6, other = "2606:2800:220:1:248:1893:25c8:1946", "8.8.8.8"
    net = FakeNetwork(ok(), refuse=[PUBLIC])
    async with client_for(sequence([v6, PUBLIC, other]), net) as c:
        await c.get("http://example.com/")
    assert net.connects == [(PUBLIC, 80), (other, 80)]


async def test_all_addresses_refusing_raises_the_usual_httpx_error() -> None:
    net = FakeNetwork(refuse=[PUBLIC])
    async with client_for(sequence([PUBLIC]), net) as c:
        with pytest.raises(httpx.ConnectError):
            await c.get("http://example.com/")


async def test_allowed_ports_apply_to_every_connection() -> None:
    net = FakeNetwork(redirect("https://example.com:8443/admin"))
    resolver = sequence([PUBLIC])
    async with client_for(resolver, net, allowed_ports=VISITOR_PORTS) as c:
        with pytest.raises(UnsafeUrl, match="port"):
            await safe_get(c, "https://example.com/", resolver=resolver)
    assert net.connects == [(PUBLIC, 443)]


async def test_unresolvable_host_is_a_fetch_error() -> None:
    async def resolve(host: str) -> list[str]:
        raise FetchError("cannot resolve")

    async with client_for(resolve, FakeNetwork()) as c:
        with pytest.raises(FetchError):
            await c.get("https://gone.test/")


async def test_make_client_uses_pinning_and_ignores_proxy_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guards the private `_pool` that PinnedTransport replaces (breaks loudly on upgrades)."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    async with make_client() as c:
        assert not c._mounts
        transport = c._transport_for_url(httpx.URL("https://example.com/"))
        assert isinstance(transport, PinnedTransport)
        assert isinstance(transport._pool, httpcore.AsyncConnectionPool)
        assert isinstance(transport._pool._network_backend, PinnedBackend)
