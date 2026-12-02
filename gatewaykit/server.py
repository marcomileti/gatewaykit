"""HTTP transport: parse requests off the wire, hand them to the Gateway, write responses.

Uses the standard library's ThreadingHTTPServer (one thread per connection) with
HTTP/1.1 keep-alive. This layer is responsible for message framing: request
bodies (Content-Length or chunked), body size limits, and always sending an
exact Content-Length so client connections stay in sync.
"""

from __future__ import annotations

import logging
import re
import socket
import string
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .gateway import Gateway
from .pipeline import Request, Response, without_headers

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 10 * 1024 * 1024
# Per-read inactivity timeout on client sockets. It bounds each recv(), not the
# whole request: a client trickling one byte per interval can still hold a
# thread (slowloris). See DECISIONS.md.
CLIENT_IDLE_TIMEOUT_SECONDS = 60
_NO_BODY_STATUSES = frozenset({204, 304})

_DIGITS = re.compile(r"[0-9]+")
_HEX_DIGITS = re.compile(r"[0-9A-Fa-f]{1,16}")
_PERCENT_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")


def client_ip(address: str) -> str:
    """Canonical client IP. On a dual-stack socket IPv4 peers appear as
    ``::ffff:1.2.3.4``; unwrap them so rate-limit keys and X-Forwarded-For see
    the same address regardless of how the gateway is bound."""
    if address.startswith("::ffff:") and "." in address:
        return address[len("::ffff:") :]
    return address


class BadRequest(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def parse_request_target(target: str) -> tuple[str, str]:
    """Split a request target into (normalized path, raw query).

    Origin-form (``/path?q``) is split by hand: ``urlsplit("//api/x")`` would
    read ``api`` as a host and return path ``/x``. Absolute-form
    (``http://host/path``) is accepted and reduced to its path.
    """
    target = target.split("#", 1)[0]
    if target.startswith("/"):
        path, _, query = target.partition("?")
    elif target.lower().startswith(("http://", "https://")):
        parts = urlsplit(target)
        path, query = parts.path or "/", parts.query
    else:
        raise BadRequest(400, "bad_request", "request target must be an absolute path")
    return normalize_path(path), query


def normalize_path(path: str) -> str:
    """Canonicalize a path so the router sees what the upstream will see.

    The gateway routes (and authenticates) on this path, but upstreams decode
    and normalize paths themselves. Any spelling that an upstream could resolve
    to a *different* route than the router matched must be removed or rejected:

    - percent-encoded unreserved characters are decoded (RFC 3986 §6.2.2.2),
      so ``/api/%69nternal`` routes as ``/api/internal``; other escapes are
      kept, upper-cased;
    - encoded ``/`` or ``\\``, NUL/control characters, a literal backslash,
      malformed escapes, ``.``/``..`` segments and empty segments (``//``) are
      rejected with 400.
    """
    if _BAD_PERCENT.search(path):
        raise BadRequest(400, "bad_request", "malformed percent-encoding in path")

    def decode_if_unreserved(match: re.Match) -> str:
        char = chr(int(match.group(1), 16))
        if char in _UNRESERVED:
            return char
        if char in "/\\" or ord(char) < 0x20 or ord(char) == 0x7F:
            raise BadRequest(400, "bad_request", "encoded separator or control character in path")
        return "%" + match.group(1).upper()

    path = _PERCENT_ESCAPE.sub(decode_if_unreserved, path)
    if "\\" in path or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in path):
        raise BadRequest(400, "bad_request", "invalid character in path")
    segments = path.split("/")[1:]
    if any(segment in (".", "..") for segment in segments):
        raise BadRequest(400, "bad_request", "dot segments are not allowed in the path")
    if "" in segments[:-1]:  # a trailing slash is fine; "//" anywhere else is not
        raise BadRequest(400, "bad_request", "empty path segments are not allowed")
    return path


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    # Default backlog is 5, which refuses connections under modest concurrency.
    request_queue_size = 128
    # On Windows SO_REUSEADDR lets two processes bind the same port; don't allow that.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, address: tuple[str, int], gateway: Gateway):
        self.gateway = gateway
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, GatewayRequestHandler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            # Dual-stack: one socket accepts both IPv6 and IPv4 clients. Without this,
            # clients resolving "localhost" to ::1 first stall (~2s on Windows) before
            # falling back to IPv4.
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            # Client went away (e.g. closed an idle keep-alive connection): routine.
            log.debug("connection from %s ended: %r", client_address[0], exc)
            return
        log.exception("unexpected error serving connection from %s", client_address[0])


class GatewayRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "GatewayKit"
    timeout = CLIENT_IDLE_TIMEOUT_SECONDS
    server: GatewayServer

    def _handle(self) -> None:
        started = time.monotonic()
        try:
            request = self._read_request()
        except BadRequest as exc:
            # The body may be unread, so the connection can't be reused safely.
            self.close_connection = True
            response = Response.error(exc.status, exc.code, exc.message)
        else:
            response = self.server.gateway.handle(request)

        self._send(response)
        log.info(
            "%s %s %s -> %d (%.1f ms)",
            self.client_address[0],
            self.command,
            self.path,
            response.status,
            (time.monotonic() - started) * 1000,
        )

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _handle

    # ------------------------------------------------------------------ #
    # Request parsing
    # ------------------------------------------------------------------ #

    def _read_request(self) -> Request:
        path, query = parse_request_target(self.path)
        return Request(
            method=self.command,
            path=path,
            query=query,
            headers=list(self.headers.items()),
            body=self._read_body(),
            client_ip=client_ip(self.client_address[0]),
            received_at=time.time(),
        )

    def _read_body(self) -> bytes:
        # Framing must be unambiguous: if the gateway and an upstream could
        # disagree on where this body ends, that is a request-smuggling vector
        # (RFC 9112 §6.3). So: at most one of each header, never both, and
        # strictly formatted values. Python's int() is too lenient on its own
        # ("+5", " 5", "1_0" all parse).
        transfer_encodings = self.headers.get_all("Transfer-Encoding") or []
        content_lengths = self.headers.get_all("Content-Length") or []
        if len(transfer_encodings) > 1 or len(content_lengths) > 1:
            raise BadRequest(400, "bad_request", "duplicate Transfer-Encoding or Content-Length header")

        if transfer_encodings:
            if content_lengths:
                raise BadRequest(400, "bad_request", "both Transfer-Encoding and Content-Length present")
            if transfer_encodings[0].strip().lower() != "chunked":
                raise BadRequest(
                    501, "not_implemented", f"unsupported Transfer-Encoding {transfer_encodings[0]!r}"
                )
            return self._read_chunked()

        if not content_lengths:
            return b""
        raw_length = content_lengths[0].strip()
        if not _DIGITS.fullmatch(raw_length):
            raise BadRequest(400, "bad_request", "invalid Content-Length")
        length = int(raw_length)
        if length > MAX_BODY_BYTES:
            raise BadRequest(413, "payload_too_large", f"request body exceeds {MAX_BODY_BYTES} bytes")
        body = self.rfile.read(length)
        if len(body) != length:
            raise BadRequest(400, "bad_request", "request body shorter than Content-Length")
        return body

    def _read_chunked(self) -> bytes:
        body = bytearray()
        while True:
            line = self.rfile.readline(1024)
            # chunk-size = 1*HEXDIG, optionally followed by ";extensions". Anything
            # else (sign, "0x", "_", empty) is rejected. Python's int(x, 16) accepts
            # "-1", and rfile.read(-1) reads until the client closes the connection,
            # pinning this thread; other negatives make read() raise ValueError.
            size_field = line.split(b";", 1)[0].rstrip(b"\r\n \t").decode("ascii", errors="replace")
            if not _HEX_DIGITS.fullmatch(size_field):
                raise BadRequest(400, "bad_request", "malformed chunk size")
            size = int(size_field, 16)
            if size == 0:
                break
            if len(body) + size > MAX_BODY_BYTES:
                raise BadRequest(413, "payload_too_large", f"request body exceeds {MAX_BODY_BYTES} bytes")
            chunk = self.rfile.read(size)
            if len(chunk) != size or self.rfile.readline(3) not in (b"\r\n", b"\n"):
                raise BadRequest(400, "bad_request", "malformed chunked body")
            body += chunk
        # Discard optional trailer fields up to the terminating blank line.
        while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
            pass
        return bytes(body)

    # ------------------------------------------------------------------ #
    # Response writing
    # ------------------------------------------------------------------ #

    def _send(self, response: Response) -> None:
        status = response.status
        bodiless = status in _NO_BODY_STATUSES or status < 200
        headers = response.headers
        if self.command == "HEAD":
            if not any(k.lower() == "content-length" for k, _ in headers) and not bodiless:
                headers = [*headers, ("Content-Length", str(len(response.body)))]
        else:
            headers = without_headers(headers, ["content-length"])
            if not bodiless:
                headers.append(("Content-Length", str(len(response.body))))

        try:
            self.send_response_only(status)
            for name, value in headers:
                self.send_header(name, value)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD" and not bodiless:
                self.wfile.write(response.body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            log.info("client %s disconnected before the response was sent", self.client_address[0])
            self.close_connection = True

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - stdlib signature
        log.debug("%s - %s", self.client_address[0], format % args)


def create_server(gateway: Gateway, host: str | None, port: int) -> GatewayServer:
    """Bind the gateway. host=None means all interfaces: dual-stack IPv6+IPv4 if
    the OS supports it, otherwise IPv4 only."""
    if host is not None:
        return GatewayServer((host, port), gateway)
    if socket.has_ipv6:
        try:
            return GatewayServer(("::", port), gateway)
        except OSError as exc:
            log.info("IPv6 dual-stack bind failed (%s); falling back to IPv4", exc)
    return GatewayServer(("0.0.0.0", port), gateway)
