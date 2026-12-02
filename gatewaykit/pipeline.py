"""The request pipeline: plain request/response values and middleware chaining.

Each route gets one handler, built once at startup:

    middleware_1 -> middleware_2 -> ... -> proxy (terminal handler)

A middleware is any callable ``(request, next_handler) -> Response``. It can
answer the request itself (e.g. 401, 429) or call ``next_handler(request)`` and
optionally inspect or modify the response. Adding a feature means writing one
such callable and adding it to the route's list in ``gateway.build_route_handler``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable


@dataclass
class Request:
    method: str
    path: str  # decoded-as-received path, without the query string
    query: str  # raw query string, without the leading "?"
    headers: list[tuple[str, str]]  # in arrival order; duplicates preserved
    body: bytes
    client_ip: str
    received_at: float  # wall-clock epoch seconds

    def header(self, name: str) -> str | None:
        return get_header(self.headers, name)


@dataclass
class Response:
    status: int
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    @classmethod
    def json(cls, status: int, payload: Any, headers: Iterable[tuple[str, str]] = ()) -> "Response":
        return cls(
            status=status,
            headers=[("Content-Type", "application/json"), *headers],
            body=json.dumps(payload).encode("utf-8"),
        )

    @classmethod
    def error(cls, status: int, code: str, message: str, headers: Iterable[tuple[str, str]] = ()) -> "Response":
        return cls.json(status, {"error": code, "message": message}, headers)


Handler = Callable[[Request], Response]
Middleware = Callable[[Request, Handler], Response]


def chain(middlewares: list[Middleware], terminal: Handler) -> Handler:
    """Compose middlewares around a terminal handler; the first runs outermost."""
    handler = terminal
    for middleware in reversed(middlewares):
        handler = _bind(middleware, handler)
    return handler


def _bind(middleware: Middleware, next_handler: Handler) -> Handler:
    def handler(request: Request) -> Response:
        return middleware(request, next_handler)

    return handler


# --------------------------------------------------------------------------- #
# Header helpers (headers are lists of (name, value) to keep duplicates intact)
# --------------------------------------------------------------------------- #

# RFC 9110 §7.6.1: connection-specific headers that must not be forwarded.
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def get_header(headers: list[tuple[str, str]], name: str) -> str | None:
    lname = name.lower()
    for key, value in headers:
        if key.lower() == lname:
            return value
    return None


def without_headers(headers: list[tuple[str, str]], names: Iterable[str]) -> list[tuple[str, str]]:
    drop = {n.lower() for n in names}
    return [(k, v) for k, v in headers if k.lower() not in drop]


def strip_hop_by_hop(headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Remove hop-by-hop headers, including any named in the Connection header."""
    drop = set(HOP_BY_HOP_HEADERS)
    for key, value in headers:
        if key.lower() == "connection":
            drop.update(token.strip().lower() for token in value.split(",") if token.strip())
    return without_headers(headers, drop)
