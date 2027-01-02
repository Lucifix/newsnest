"""The web client for everything someone other than the owner can start, and for addresses strangers choose.

The server stands inside the home network, so a feed, a link in a feed or a redirect could point at the router or
another device at home. This client:
- connects to public addresses only. The check is made on the address it then connects to, for every redirect:
  a name looked up twice can give a public address first and a home address second.
- stops after TOTAL_SECONDS and MAX_BYTES. The usual timeout only counts silence, so a site sending one byte a
  second would never end.

Behind an outgoing proxy (HTTPS_PROXY) the proxy makes the connection, so there only the name can be checked.
A device at home with a public IPv6 address can't be told apart from the internet.

httpx has no setting for how a connection is made, so _guard() reaches into a private part of it (httpx 0.28,
httpcore 1.0). If an update moves that, SafeClient refuses to start; tests/test_safeweb.py covers it.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
import time

import httpcore
import httpx

MAX_BYTES = 5_000_000      # after unpacking
TOTAL_SECONDS = 30.0
MAX_TAGS = 50_000          # an ordinary article page has a few thousand; reading one takes much longer the more it has

# NAT64: addresses that stand for an IPv4 one, home addresses included
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not (ip.version == 6 and any(ip in net for net in _NAT64))


def look_up(host: str, port: int) -> list[str]:
    """Every address the host has. Raises socket.gaierror or UnicodeError when it has none."""
    return list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)))


def resolves_public(host: str, port: int) -> bool:
    return all(is_public(a) for a in look_up(host, port))


class TooLarge(httpx.TransportError):
    pass


class _Clock(threading.local):
    """When the request running in this thread has to be done."""
    end: float | None = None

    def left(self, timeout: float | None) -> float | None:
        if self.end is None:
            return timeout
        left = self.end - time.monotonic()
        if left <= 0:
            raise httpcore.ReadTimeout(f"took longer than {TOTAL_SECONDS:g} seconds in total")
        return left if timeout is None else min(timeout, left)


class _Stream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream, clock: _Clock):
        self._stream, self._clock = stream, clock

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, self._clock.left(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, self._clock.left(timeout))

    def start_tls(self, ssl_context: ssl.SSLContext, server_hostname: str | None = None,
                  timeout: float | None = None) -> httpcore.NetworkStream:
        return _Stream(self._stream.start_tls(ssl_context, server_hostname, self._clock.left(timeout)), self._clock)

    def get_extra_info(self, info: str):
        return self._stream.get_extra_info(info)

    def close(self) -> None:
        self._stream.close()


class _Backend(httpcore.NetworkBackend):
    def __init__(self, clock: _Clock, public_only: bool):
        self._clock, self._public_only = clock, public_only
        self._real = httpcore.SyncBackend()

    def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
                    socket_options=None) -> httpcore.NetworkStream:
        addresses = [host]
        if self._public_only:
            try:
                addresses = look_up(host, port)
            except (OSError, UnicodeError):
                raise httpcore.ConnectError(f"{host} doesn't exist") from None
            if not addresses or not all(is_public(a) for a in addresses):
                raise httpcore.ConnectError(f"{host} is not on the public internet")
        error: Exception | None = None
        for address in addresses:   # the checked address itself, so nothing is looked up again
            try:
                stream = self._real.connect_tcp(address, port, self._clock.left(timeout), local_address, socket_options)
                return _Stream(stream, self._clock)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
        raise error

    def sleep(self, seconds: float) -> None:
        self._real.sleep(seconds)


class SafeClient(httpx.Client):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # For every request and answer, redirects included
        self.event_hooks = {"request": [*self.event_hooks["request"], self._check_proxied],
                            "response": [_drop_redirect_body, *self.event_hooks["response"]]}
        self._clock = _Clock()
        self._guard(self._transport, proxied=False)
        for transport in self._mounts.values():   # the outgoing proxies from the environment
            if transport is not None:
                self._guard(transport, proxied=True)

    def _guard(self, transport: httpx.BaseTransport, proxied: bool) -> None:
        pool = getattr(transport, "_pool", None)
        if not hasattr(pool, "_network_backend"):
            raise RuntimeError("this version of httpx can't be limited to public addresses")
        pool._network_backend = _Backend(self._clock, public_only=not proxied)

    def _check_proxied(self, request: httpx.Request) -> None:
        if self._transport_for_url(request.url) is self._transport:
            return   # not through a proxy: the connection itself is checked
        host, port = request.url.host, request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            public = resolves_public(host, port)
        except (OSError, UnicodeError):
            raise httpx.ConnectError(f"{host} can't be looked up from here", request=request) from None
        if not public:
            raise httpx.ConnectError(f"{host} is not on the public internet", request=request)

    def send(self, request: httpx.Request, *, stream: bool = False, **kwargs) -> httpx.Response:
        """With stream=True the caller limits the size while reading; the time limit still holds."""
        self._clock.end = time.monotonic() + TOTAL_SECONDS
        response = super().send(request, stream=True, **kwargs)
        if stream:
            return response
        try:
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise TooLarge(f"{request.url.host} sent more than {MAX_BYTES // 10**6} MB", request=request)
        finally:
            response.close()
        response._content = bytes(body)   # what response.read() would have set
        return response


def _drop_redirect_body(response: httpx.Response) -> None:
    """httpx reads what comes with a redirect before following it, however much that is. Nobody needs it."""
    if response.has_redirect_location:
        response.close()
        response._content = b""
