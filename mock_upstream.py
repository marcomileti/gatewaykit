"""A small, dependency-free mock upstream service for tests and local demos.

Endpoints (any method; matched on the path's trailing segments, so
``/api/orders/slow`` behaves like ``/slow``):
    .../healthz          200 {"status": "ok"}
    .../status/<code>    responds with that status code
    .../slow?delay=<s>   sleeps <s> seconds, then echoes
    .../cookies          sets two Set-Cookie headers (duplicate header handling)
    .../chunked          responds with Transfer-Encoding: chunked
    .../drip?chunks=&interval=   sends a chunked body slowly, piece by piece
    .../drop             closes the connection without responding
    anything else        echoes the request back as JSON

Every response carries ``X-Upstream: <name>`` so tests can see which upstream
served it. Run standalone:

    python mock_upstream.py --port 3001 --port 3002
    python mock_upstream.py --config gateway.yaml   # one per upstream port in the config
"""

from __future__ import annotations

import argparse
import errno
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class MockUpstreamServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, host: str, port: int, name: str | None = None):
        if ":" in host:
            self.address_family = socket.AF_INET6
        super().__init__((host, port), MockUpstreamHandler)
        self.name = name or f"upstream-{self.server_address[1]}"
        self.request_count = 0
        self._count_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            # Dual-stack: accept IPv4 too, so "localhost" works whichever family resolves first.
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    @property
    def port(self) -> int:
        return self.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def handle_error(self, request, client_address) -> None:
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)

    def record_request(self) -> None:
        with self._count_lock:
            self.request_count += 1

    def start(self) -> "MockUpstreamServer":
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.05}, name=self.name, daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


class MockUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mock-upstream/1.0"
    server: MockUpstreamServer

    def _handle(self) -> None:
        self.server.record_request()
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""

        # Match on the trailing segments so behaviour is the same whether or not
        # the gateway stripped the route prefix (e.g. /api/x/slow vs /slow).
        segments = url.path.rstrip("/").split("/")
        last = segments[-1]
        if last == "healthz":
            return self._json(200, {"status": "ok", "upstream": self.server.name})
        if len(segments) >= 2 and segments[-2] == "status" and last.isdigit():
            code = int(last)
            return self._json(code, {"status": code, "upstream": self.server.name})
        if last == "slow":
            time.sleep(float(query.get("delay", ["1"])[0]))
        if last == "cookies":
            return self._json(200, {"ok": True}, extra=[("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")])
        if last == "chunked":
            return self._chunked([b'{"chunked": ', b"true}"])
        if last == "drip":
            pieces = int(query.get("chunks", ["5"])[0])
            interval = float(query.get("interval", ["0.2"])[0])
            return self._chunked([b"."] * pieces, interval=interval)
        if last == "drop":
            self.close_connection = True
            return None

        echo = {
            "upstream": self.server.name,
            "method": self.command,
            "path": url.path,
            "query": url.query,
            "headers": {k: v for k, v in self.headers.items()},
            "body": body.decode("utf-8", errors="replace"),
        }
        return self._json(200, echo)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _handle

    def _json(self, status: int, payload: dict, extra: list[tuple[str, str]] = ()) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Upstream", self.server.name)
        self.send_header("X-Powered-By", "mock")
        for name, value in extra:
            self.send_header(name, value)
        if status in (204, 304):
            self.end_headers()
            return
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _chunked(self, chunks: list[bytes], interval: float = 0.0) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Upstream", self.server.name)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.wfile.flush()
            time.sleep(interval)
        self.wfile.write(b"0\r\n\r\n")

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


def start_mock_upstream(port: int = 0, name: str | None = None, host: str = "127.0.0.1") -> MockUpstreamServer:
    """Start a mock in a background thread.

    host="::" means "all interfaces, dual-stack", the same as the gateway's default
    bind: if IPv6 is unavailable it falls back to IPv4 ("0.0.0.0"). A port that is
    already in use is not a reason to fall back, so that error is raised as-is.
    """
    if host == "::":
        if socket.has_ipv6:
            try:
                return MockUpstreamServer("::", port, name).start()
            except OSError as exc:
                if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None)):
                    raise
        host = "0.0.0.0"
    return MockUpstreamServer(host, port, name).start()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run mock upstream servers")
    parser.add_argument("--port", type=int, action="append", default=[], help="port to serve (repeatable)")
    parser.add_argument("--config", help="start one mock per upstream port found in this gateway config")
    args = parser.parse_args()

    ports = list(args.port)
    if args.config:
        from gatewaykit.config import load_config

        cfg = load_config(args.config)
        ports += sorted({t.port for r in cfg.routes for t in r.upstream.targets})
    if not ports:
        parser.error("give at least one --port or --config")

    servers = [start_mock_upstream(p, host="::") for p in ports]
    print("mock upstreams on:", ", ".join(s.url for s in servers))
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        for s in servers:
            s.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
