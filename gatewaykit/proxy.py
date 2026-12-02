"""Terminal pipeline handler: forward a request to an upstream and return its response.

One upstream connection per request, closed in ``finally`` on every path. The
response body is fully buffered so later middleware (transforms) can rewrite it
and so the gateway always sends an exact Content-Length to the client.

Timeouts are a *total* deadline for the whole exchange (connect, send, wait for
headers, read body). A plain socket timeout would only bound each individual
read, so an upstream trickling bytes slowly could hold a request open forever.

Failure mapping:
    deadline exceeded                      -> 504 gateway_timeout
    connect refused / reset / DNS failure  -> 502 bad_gateway
    malformed or truncated upstream reply  -> 502 bad_gateway
    upstream's own 4xx/5xx                 -> passed through unchanged
"""

from __future__ import annotations

import http.client
import logging
import socket
import time

from .balancer import make_balancer
from .config import RouteConfig, Target
from .pipeline import Request, Response, strip_hop_by_hop, without_headers

log = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 50 * 1024 * 1024
_READ_SIZE = 64 * 1024

# Headers the proxy sets itself; any client-supplied values are replaced.
_REWRITTEN_REQUEST_HEADERS = ("host", "content-length", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto")
_METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})


class UpstreamTimeout(Exception):
    pass


class UpstreamError(Exception):
    pass


def rewrite_path(route_path: str, request_path: str, strip_prefix: bool) -> str:
    """Path to send upstream. With strip_prefix, /api/products/123 -> /123 and /api/products -> /."""
    if not strip_prefix or route_path == "/":
        return request_path
    # The router guarantees request_path == route_path or starts with route_path + "/".
    return request_path[len(route_path) :] or "/"


class UpstreamProxy:
    def __init__(self, route: RouteConfig, timeout: float):
        self.route = route
        self.timeout = timeout
        # One balancer per route proxy: balancing state is never shared between routes.
        self.balancer = make_balancer(route.upstream)

    def __call__(self, request: Request) -> Response:
        # choose() takes and releases the balancer's lock; all I/O below runs unlocked.
        target = self.balancer.choose()
        path = target.base_path + rewrite_path(self.route.path, request.path, self.route.strip_prefix)
        if request.query:
            path = f"{path}?{request.query}"

        try:
            return self._exchange(target, request, path)
        except UpstreamTimeout:
            log.warning("upstream %s timed out after %.3gs: %s %s", target.url, self.timeout, request.method, path)
            return Response.error(504, "gateway_timeout", f"upstream did not respond within {self.timeout:g}s")
        except UpstreamError as exc:
            log.warning("upstream %s failed: %s %s: %s", target.url, request.method, path, exc)
            return Response.error(502, "bad_gateway", "upstream service is unavailable or sent an invalid response")

    def _exchange(self, target: Target, request: Request, path: str) -> Response:
        deadline = time.monotonic() + self.timeout
        conn_cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(target.host, target.port, timeout=self.timeout)
        conn._create_connection = _connector(deadline)  # connect within the same total deadline
        try:
            conn.connect()
            # getresponse() may detach conn.sock, so keep our own reference for deadline updates.
            sock = conn.sock
            _apply_deadline(sock, deadline)
            conn.putrequest(request.method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in self._upstream_headers(request, target):
                conn.putheader(name, value)
            conn.endheaders(request.body or None)

            _apply_deadline(sock, deadline)
            upstream = conn.getresponse()
            body = _read_body(upstream, sock, deadline)
            return Response(
                status=upstream.status,
                headers=self._client_headers(upstream.getheaders(), request.method),
                body=body,
            )
        except (TimeoutError, socket.timeout) as exc:
            raise UpstreamTimeout() from exc
        except (OSError, http.client.HTTPException) as exc:
            raise UpstreamError(repr(exc)) from exc
        finally:
            conn.close()

    @staticmethod
    def _upstream_headers(request: Request, target: Target) -> list[tuple[str, str]]:
        headers = without_headers(strip_hop_by_hop(request.headers), _REWRITTEN_REQUEST_HEADERS)

        prior = request.header("X-Forwarded-For")
        headers.append(("X-Forwarded-For", f"{prior}, {request.client_ip}" if prior else request.client_ip))
        original_host = request.header("Host")
        if original_host:
            headers.append(("X-Forwarded-Host", original_host))
        headers.append(("X-Forwarded-Proto", "http"))
        headers.append(("Host", target.netloc))
        if request.body or request.method in _METHODS_WITH_BODY:
            headers.append(("Content-Length", str(len(request.body))))
        return headers

    @staticmethod
    def _client_headers(headers: list[tuple[str, str]], method: str) -> list[tuple[str, str]]:
        cleaned = strip_hop_by_hop(headers)
        if method == "HEAD":
            # A HEAD response has no body; keep the upstream's advertised length.
            return cleaned
        # The server sets Content-Length from the (decoded) buffered body.
        return without_headers(cleaned, ["content-length"])


def _connector(deadline: float):
    """Replacement for socket.create_connection that honours one total deadline.

    The stdlib version applies its timeout to *each* resolved address in turn,
    so a hostname with two unresponsive addresses (e.g. ``localhost`` -> ::1 and
    127.0.0.1) could take twice the configured timeout. Here every attempt gets
    only the time remaining. (DNS resolution itself is not bounded; see DECISIONS.md.)
    """

    def create_connection(address, timeout=None, source_address=None):
        host, port = address
        last_error: OSError | None = None
        for family, sock_type, proto, _, sockaddr in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("upstream deadline exceeded while connecting")
            sock = socket.socket(family, sock_type, proto)
            try:
                sock.settimeout(remaining)
                sock.connect(sockaddr)
                return sock
            except OSError as exc:
                sock.close()
                last_error = exc
        raise last_error or OSError(f"no addresses found for {host}")

    return create_connection


def _apply_deadline(sock: socket.socket, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("upstream deadline exceeded")
    sock.settimeout(remaining)


def _read_body(upstream: http.client.HTTPResponse, sock: socket.socket, deadline: float) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        _apply_deadline(sock, deadline)
        chunk = upstream.read1(_READ_SIZE)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise UpstreamError(f"response body exceeds {MAX_RESPONSE_BYTES} bytes")
        chunks.append(chunk)
