"""Shared test harness: real gateway + real mock upstreams over real sockets."""

from __future__ import annotations

import http.client
import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

import pytest

from gatewaykit.config import GatewayConfig, parse_config
from gatewaykit.gateway import Gateway
from gatewaykit.server import create_server
from mock_upstream import MockUpstreamServer, start_mock_upstream


@dataclass
class Result:
    status: int
    headers: http.client.HTTPMessage
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


def send(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
) -> Result:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return Result(resp.status, resp.headers, resp.read())
    finally:
        conn.close()


@contextmanager
def running_gateway(config: GatewayConfig | dict) -> Iterator[int]:
    """Start a gateway on an ephemeral port; yield the port."""
    if isinstance(config, dict):
        config = parse_config(config)
    server = create_server(Gateway(config), "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server.port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture(scope="session")
def upstream_a() -> Iterator[MockUpstreamServer]:
    server = start_mock_upstream(name="upstream-a")
    yield server
    server.stop()


@pytest.fixture(scope="session")
def upstream_b() -> Iterator[MockUpstreamServer]:
    server = start_mock_upstream(name="upstream-b")
    yield server
    server.stop()


@pytest.fixture
def dead_upstream_url() -> str:
    """A URL with nothing listening on it."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"
