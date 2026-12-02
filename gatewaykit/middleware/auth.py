"""API key authentication middleware.

Missing and invalid keys both get 401: the client has not authenticated, and
not distinguishing the two avoids telling a caller whether a key exists. Keys
are compared in constant time, and the key header is removed before the request
is forwarded so upstreams never see client credentials.

Every 401 carries a ``WWW-Authenticate`` challenge, which RFC 9110 §11.6.1
requires. There is no registered scheme for API keys, so it uses the common
``ApiKey`` scheme and names the header the key must be sent in.
"""

from __future__ import annotations

import dataclasses
import hmac
import logging

from ..config import AuthConfig
from ..pipeline import Handler, Request, Response, without_headers

log = logging.getLogger(__name__)


class ApiKeyAuth:
    def __init__(self, config: AuthConfig):
        self.header = config.header
        self._keys = tuple(k.encode("utf-8") for k in config.keys)
        self.challenge = f'ApiKey header="{_quote(config.header)}"'

    def __call__(self, request: Request, next_handler: Handler) -> Response:
        presented = request.header(self.header)
        if not presented:
            return self._unauthorized(f"missing API key in {self.header} header")
        if not self._is_valid(presented):
            log.info("rejected invalid API key from %s on %s", request.client_ip, request.path)
            return self._unauthorized("invalid API key")
        forwarded = dataclasses.replace(request, headers=without_headers(request.headers, [self.header]))
        return next_handler(forwarded)

    def _is_valid(self, presented: str) -> bool:
        # http.server decodes header bytes as latin-1; re-encoding recovers the raw bytes,
        # which for a UTF-8 client equal the UTF-8 encoding of the configured key.
        candidate = presented.encode("latin-1", errors="replace")
        # Check every key (no early exit) so timing doesn't reveal which, if any, matched.
        matched = False
        for key in self._keys:
            matched |= hmac.compare_digest(candidate, key)
        return matched

    def _unauthorized(self, message: str) -> Response:
        return Response.error(401, "unauthorized", message, headers=[("WWW-Authenticate", self.challenge)])


def _quote(value: str) -> str:
    """Escape a value for an RFC 9110 quoted-string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')
