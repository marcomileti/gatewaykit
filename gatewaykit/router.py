"""Map a request path and method to a configured route.

Matching is by path prefix on segment boundaries: route ``/api/users`` matches
``/api/users`` and ``/api/users/42`` but not ``/api/usersettings``. When several
routes match, the longest (most specific) prefix wins, independent of the order
routes appear in the config.
"""

from __future__ import annotations

from typing import Iterable

from .config import RouteConfig


class RouteNotFound(Exception):
    pass


class MethodNotAllowed(Exception):
    def __init__(self, allowed: Iterable[str]):
        self.allowed = sorted(allowed)
        super().__init__(", ".join(self.allowed))


def path_matches(prefix: str, path: str) -> bool:
    if prefix == "/":
        return True
    return path == prefix or path.startswith(prefix + "/")


class Router:
    def __init__(self, routes: Iterable[RouteConfig]):
        # Routes are immutable after startup, so lookups need no locking.
        self._routes = sorted(routes, key=lambda r: len(r.path), reverse=True)

    def resolve(self, method: str, path: str) -> RouteConfig:
        for route in self._routes:
            if path_matches(route.path, path):
                if method not in route.methods:
                    raise MethodNotAllowed(route.methods)
                return route
        raise RouteNotFound(path)
