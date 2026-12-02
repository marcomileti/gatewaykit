"""Terminal pipeline handler: forward a request to an upstream and return its response.

One upstream connection per request, closed in ``finally`` on every path. The
response body is fully buffered so later middleware (transforms) can rewrite it
and so the gateway always sends an exact Content-Length to the client.
"""

from __future__ import annotations

import http.client
import logging

from .config import RouteConfig, Target
from .pipeline import Request, Response, get_header, strip_hop_by_hop, without_headers

log = logging.getLogger(__name__)

# Headers the proxy sets itself; any client-supplied values are replaced.
_REWRITTEN_REQUEST_HEADERS = ("host", "content-length", "x-forwarded-host", "x-forwarded-proto")
_METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})


class UpstreamProxy:
    def __init__(self, route: RouteConfig, timeout: float):
        self.route = route
        self.timeout = timeout

    def __call__(self, request: Request) -> Response:
        target = self._choose_target()
        path = target.base_path + request.path
        if request.query:
            path = f"{path}?{request.query}"

        conn_cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(target.host, target.port, timeout=self.timeout)
        try:
            conn.putrequest(request.method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in self._upstream_headers(request, target):
                conn.putheader(name, value)
            conn.endheaders(request.body or None)
            upstream = conn.getresponse()
            body = upstream.read()
            return Response(
                status=upstream.status,
                headers=self._client_headers(upstream.getheaders(), request.method),
                body=body,
            )
        except (OSError, http.client.HTTPException) as exc:
            log.warning("upstream %s failed for %s %s: %r", target.url, request.method, path, exc)
            return Response.error(502, "bad_gateway", "upstream service is unavailable")
        finally:
            conn.close()

    def _choose_target(self) -> Target:
        # Load balancing is not implemented yet; see DECISIONS.md.
        return self.route.upstream.targets[0]

    @staticmethod
    def _upstream_headers(request: Request, target: Target) -> list[tuple[str, str]]:
        headers = without_headers(strip_hop_by_hop(request.headers), _REWRITTEN_REQUEST_HEADERS)

        forwarded_for = request.header("X-Forwarded-For")
        headers = without_headers(headers, ["x-forwarded-for"])
        headers.append(
            ("X-Forwarded-For", f"{forwarded_for}, {request.client_ip}" if forwarded_for else request.client_ip)
        )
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
