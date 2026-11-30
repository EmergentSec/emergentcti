"""A GET bounded in size, time, redirects and reachable addresses."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from concurrent.futures import Future
from threading import Thread
from typing import NamedTuple
from urllib.parse import urljoin

import httpx

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_global(address: str) -> bool:
    """Whether ``address`` is public, judging an embedded IPv4 address too."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address | None] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            candidates = [ip.ipv4_mapped]
        candidates.append(ip.sixtofour)
        candidates.extend(ip.teredo or ())
        if ip in _NAT64:
            candidates.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return all(c is None or (c.is_global and not c.is_multicast) for c in candidates)


def origin_of(url: httpx.URL) -> str:
    return f"{url.scheme}://{url.netloc.decode('ascii', 'replace').rpartition('@')[2]}"


class _Response(NamedTuple):
    body: bytes
    content_type: str | None
    #: ``scheme://host[:port]`` that served the body, after any redirects.
    origin: str


class BoundedFetch:
    MAX_RESPONSE_BYTES = 8 * 1024 * 1024
    MAX_REDIRECTS = 3
    #: Wall-clock limit for one fetch: every redirect hop plus the whole body.
    FETCH_TIMEOUT_SECONDS = 30.0
    #: How long past that limit a fetch stuck in a call asyncio cannot interrupt
    #: (a DNS lookup) is waited for before it is abandoned.
    FETCH_ABANDON_GRACE_SECONDS = 1.0

    @staticmethod
    def _resolve(host: str) -> list[str]:
        """Every address ``host`` resolves to. ``getaddrinfo`` also reads odd IPv4 forms."""
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        return [str(entry[4][0]) for entry in found]

    async def _is_public(self, host: str, response: httpx.Response) -> bool:
        """Whether the host that sent ``response`` is public, or may be."""
        stream = response.extensions.get("network_stream")
        try:
            peer = stream.get_extra_info("server_addr") if stream is not None else None
            if peer and _is_global(str(peer[0])):
                return True  # Whatever its name resolves to now.
            addresses = await asyncio.to_thread(self._resolve, host)
            return not addresses or any(_is_global(address) for address in addresses)
        except (OSError, UnicodeError, ValueError):
            return True

    async def _is_only_public(self, host: str) -> bool:
        """Whether every address of ``host`` is public.

        The connection resolves the name again, so a name whose answer changes
        in between (DNS rebinding) is not caught.
        """
        try:
            addresses = await asyncio.to_thread(self._resolve, host)
            return bool(addresses) and all(_is_global(address) for address in addresses)
        except (OSError, UnicodeError, ValueError):
            return False

    async def _fetch_response_async(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float,
    ) -> _Response:
        """Bound the entire redirect chain and raw transfer by one deadline."""
        current = url
        request_headers = {**(headers or {}), "Accept-Encoding": "identity"}
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                for redirect_count in range(self.MAX_REDIRECTS + 1):
                    target = httpx.URL(current)
                    if target.scheme not in {"http", "https"} or not target.host:
                        raise ValueError("Feed URL must use HTTP or HTTPS")
                    async with client.stream(
                        "GET", current, params=params, headers=request_headers
                    ) as response:
                        if response.status_code in {301, 302, 303, 307, 308}:
                            location = response.headers.get("location")
                            if not location or redirect_count >= self.MAX_REDIRECTS:
                                raise ValueError("Feed redirect limit reached")
                            next_url = urljoin(str(response.url), location)
                            next_target = httpx.URL(next_url)
                            if (next_target.scheme, next_target.host, next_target.port) != (
                                target.scheme,
                                target.host,
                                target.port,
                            ):
                                request_headers = {"Accept-Encoding": "identity"}
                            if (
                                next_target.host != target.host
                                and await self._is_public(target.host, response)
                                and not await self._is_only_public(next_target.host)
                            ):
                                raise ValueError("Feed redirect to a non-public address")
                            current = next_url
                            params = None
                            continue
                        response.raise_for_status()
                        # Decoding could expand past the size cap before it is checked.
                        encoding = response.headers.get("content-encoding", "").strip().lower()
                        if encoding not in {"", "identity"}:
                            raise ValueError("Encoded feed response is not supported")
                        length = response.headers.get("content-length")
                        if (
                            length is not None
                            and length.isdecimal()
                            and int(length) > self.MAX_RESPONSE_BYTES
                        ):
                            raise ValueError("Feed response exceeds size limit")
                        content = bytearray()
                        async for chunk in response.aiter_raw():
                            content.extend(chunk)
                            if len(content) > self.MAX_RESPONSE_BYTES:
                                raise ValueError("Feed response exceeds size limit")
                        return _Response(
                            bytes(content), response.headers.get("content-type"), origin_of(target)
                        )
        raise ValueError("Feed redirect limit reached")

    def _fetch_response(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> _Response:
        """Fetch from a synchronous caller, returning or raising within a bound.

        ``asyncio.timeout`` interrupts every network wait, but not a DNS lookup:
        that runs in a thread which closing the event loop waits for. So the loop
        runs in its own daemon thread, which is abandoned if it overstays. This
        also works when the calling thread already runs an event loop.
        """
        limit = self.FETCH_TIMEOUT_SECONDS if timeout is None else timeout
        result: Future[_Response] = Future()

        def fetch() -> None:
            try:
                value = asyncio.run(
                    self._fetch_response_async(url, params=params, headers=headers, timeout=limit)
                )
            except BaseException as exc:
                result.set_exception(exc)
            else:
                result.set_result(value)

        Thread(target=fetch, name="feed-fetch", daemon=True).start()
        return result.result(timeout=limit + self.FETCH_ABANDON_GRACE_SECONDS)

    def _fetch_bytes(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        return self._fetch_response(url, params=params, headers=headers, timeout=timeout).body
