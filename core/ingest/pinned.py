"""An httpx transport that connects only to IP addresses it has just validated.

`core.ingest.safety.validate_url` checks what a host resolves to, but a plain client resolves
again when it connects, so a DNS-rebinding attacker could answer differently the second time.
Here resolution, validation and connect are one step: the network backend resolves the host,
rejects it if any address is non-public, and opens the TCP connection to a validated address.
httpcore takes the TLS server name and the Host header from the request URL, not from the TCP
target, so SNI and certificate verification still use the hostname.
"""

# The `timeout` parameters are dictated by the httpcore network backend interface.
# ruff: noqa: ASYNC109
import asyncio
import ipaddress
from collections.abc import Iterable
from typing import cast

import httpcore
import httpx

from core.ingest.errors import UnsafeUrl
from core.ingest.safety import Resolver, resolve_public_addresses, system_resolver

MAX_CONNECT_ATTEMPTS = 4


def _ipv4_first(addresses: list[str]) -> list[str]:
    return sorted(addresses, key=lambda a: ipaddress.ip_address(a.split("%", 1)[0]).version)


class PinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        resolver: Resolver = system_resolver,
        *,
        allowed_ports: frozenset[int] | None = None,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._resolver = resolver
        self._allowed_ports = allowed_ports
        # cast: pyright sees httpcore's stub class for the case where anyio is not installed
        self._inner = inner or cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if self._allowed_ports is not None and port not in self._allowed_ports:
            raise UnsafeUrl(f"port not allowed: {port}")
        try:
            addresses = await asyncio.wait_for(
                resolve_public_addresses(host, self._resolver), timeout
            )
        except TimeoutError as e:
            raise httpcore.ConnectTimeout(f"resolving {host!r} timed out") from e
        *fallbacks, last = _ipv4_first(addresses)[:MAX_CONNECT_ATTEMPTS]

        async def connect(address: str) -> httpcore.AsyncNetworkStream:
            return await self._inner.connect_tcp(
                address,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

        for address in fallbacks:
            try:
                return await connect(address)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                continue
        return await connect(last)

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise UnsafeUrl("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class PinnedTransport(httpx.AsyncHTTPTransport):
    """httpx has no public way to set httpcore's network backend, so this replaces the pool the
    base class builds. `tests/test_ingest_pinned.py` guards that private attribute."""

    def __init__(
        self,
        resolver: Resolver = system_resolver,
        *,
        allowed_ports: frozenset[int] | None = None,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=5.0,
            network_backend=PinnedBackend(resolver, allowed_ports=allowed_ports, inner=inner),
        )
