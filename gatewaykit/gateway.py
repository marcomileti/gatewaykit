"""Transport-independent request dispatch: health, routing, and per-route pipelines.

``Gateway.handle`` takes a parsed ``Request`` and returns a ``Response``; it
knows nothing about sockets. ``server.py`` owns the HTTP wire handling.
"""

from __future__ import annotations

import logging
import time

from .config import GatewayConfig, RouteConfig
from .middleware.auth import ApiKeyAuth
from .middleware.ratelimit import RateLimit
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

    # Each route gets its own limiter; routes without an override get their own
    # instance of the global settings.
    rate_limit = config.rate_limit_for(route)
    limiter = RateLimit(rate_limit) if rate_limit is not None else None
    # Config validation only admits auth types implemented here, so no route
    # with auth configured can ever be served unauthenticated.
    auth = ApiKeyAuth(route.auth) if route.auth is not None else None

    # Order of rate limit vs auth depends on the bucket key:
    # - per: ip     -> limit first. Bad-key attempts count against the caller's
    #                  own bucket, throttling key guessing without affecting others.
    # - per: global -> auth first. Otherwise unauthenticated traffic could drain
    #                  the single shared bucket and lock out every legitimate client.
    if limiter is not None and rate_limit.per == "global":
        middlewares += [m for m in (auth, limiter) if m is not None]
    else:
        middlewares += [m for m in (limiter, auth) if m is not None]

    targets = route.upstream.targets
    if route.upstream.balance == "round_robin" and len(targets) > 1 and any(t.weight != 1 for t in targets):
        # Plain round robin ignores weights by design; say so rather than silently
        # distributing evenly when the config looks like it expects a weighted split.
        log.warning(
            "route %s: balance is round_robin, so target weights %s are ignored; "
            "use weighted_round_robin to apply them",
            route.path,
            [t.weight for t in targets],
        )

    for section in route.unsupported:
        log.warning("route %s: %r is not implemented; section ignored", route.path, section)

    return chain(middlewares, UpstreamProxy(route, timeout=config.timeout_for(route)))
