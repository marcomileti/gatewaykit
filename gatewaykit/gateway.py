"""Transport-independent request dispatch: health, routing, and per-route pipelines.

``Gateway.handle`` takes a parsed ``Request`` and returns a ``Response``; it
knows nothing about sockets. ``server.py`` owns the HTTP wire handling.
"""

from __future__ import annotations

import logging
import time

from .config import GatewayConfig, RouteConfig
from .pipeline import Handler, Middleware, Request, Response, chain
from .proxy import UpstreamProxy
from .router import MethodNotAllowed, RouteNotFound, Router

log = logging.getLogger(__name__)

HEALTH_PATH = "/health"


class Gateway:
    def __init__(self, config: GatewayConfig):
        self.config = config
        self.router = Router(config.routes)
        self._handlers: dict[str, Handler] = {r.path: build_route_handler(r, config) for r in config.routes}
        self._started = time.monotonic()

    def handle(self, request: Request) -> Response:
        # /health is owned by the gateway and is never routed upstream.
        if request.path == HEALTH_PATH:
            return self._health(request)

        try:
            route = self.router.resolve(request.method, request.path)
        except RouteNotFound:
            return Response.error(404, "not_found", f"no route matches {request.path}")
        except MethodNotAllowed as exc:
            return Response.error(
                405,
                "method_not_allowed",
                f"{request.method} is not allowed on this route",
                headers=[("Allow", ", ".join(exc.allowed))],
            )

        try:
            return self._handlers[route.path](request)
        except Exception:
            log.exception("unhandled error on route %s", route.path)
            return Response.error(500, "internal_error", "the gateway failed to process the request")

    def _health(self, request: Request) -> Response:
        if request.method not in ("GET", "HEAD"):
            return Response.error(405, "method_not_allowed", "use GET /health", headers=[("Allow", "GET, HEAD")])
        uptime = int(time.monotonic() - self._started)
        return Response.json(200, {"status": "healthy", "uptime_seconds": uptime})


def build_route_handler(route: RouteConfig, config: GatewayConfig) -> Handler:
    """Assemble the middleware chain for one route. Order matters: outermost first."""
    middlewares: list[Middleware] = []

    if route.auth is not None:
        # Fail closed: never expose an upstream whose config demands auth we can't check.
        log.warning("route %s: auth is not implemented yet; requests will be rejected with 503", route.path)
        middlewares.append(_reject_unavailable("auth"))

    if config.rate_limit_for(route) is not None:
        log.warning("route %s: rate limiting is not implemented yet; limits are not enforced", route.path)

    if len(route.upstream.targets) > 1:
        log.warning(
            "route %s: load balancing is not implemented yet; all traffic goes to %s",
            route.path,
            route.upstream.targets[0].url,
        )

    for section in route.unsupported:
        log.warning("route %s: %r is not implemented; section ignored", route.path, section)

    return chain(middlewares, UpstreamProxy(route, timeout=config.timeout_for(route)))


def _reject_unavailable(feature: str) -> Middleware:
    def middleware(request: Request, next_handler: Handler) -> Response:
        return Response.error(
            503, "feature_unavailable", f"this route requires {feature}, which this gateway does not support yet"
        )

    return middleware
