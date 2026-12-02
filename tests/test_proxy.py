"""Prefix stripping, timeouts (global and per-route), and upstream failure handling."""

import threading
import time

import pytest

from gatewaykit.proxy import rewrite_path
from tests.conftest import running_gateway, send


def route(path, url, **extra):
    return {"path": path, "methods": ["GET", "POST"], "upstream": {"url": url, **extra.pop("upstream", {})}, **extra}


# --- prefix stripping -------------------------------------------------------------


@pytest.mark.parametrize(
    "route_path, request_path, strip, expected",
    [
        ("/api/products", "/api/products/123", True, "/123"),
        ("/api/products", "/api/products", True, "/"),
        ("/api/products", "/api/products/", True, "/"),
        ("/api/legacy", "/api/legacy/v1/data", True, "/v1/data"),
        ("/api/users", "/api/users/1", False, "/api/users/1"),
        ("/", "/anything", True, "/anything"),
    ],
)
def test_rewrite_path(route_path, request_path, strip, expected):
    assert rewrite_path(route_path, request_path, strip) == expected


def test_strip_prefix_end_to_end(upstream_a):
    config = {
        "routes": [
            route("/shop", upstream_a.url, strip_prefix=True),
            route("/keep", upstream_a.url, strip_prefix=False),
        ]
    }
    with running_gateway(config) as port:
        stripped = send(port, "GET", "/shop/items/9?color=red").json()
        assert (stripped["path"], stripped["query"]) == ("/items/9", "color=red")
        assert send(port, "GET", "/shop").json()["path"] == "/"
        assert send(port, "GET", "/keep/items/9").json()["path"] == "/keep/items/9"


def test_upstream_base_path_is_prepended(upstream_a):
    config = {"routes": [route("/shop", upstream_a.url + "/v2", strip_prefix=True)]}
    with running_gateway(config) as port:
        assert send(port, "GET", "/shop/items").json()["path"] == "/v2/items"


# --- timeouts ---------------------------------------------------------------------


def test_route_timeout_returns_504(upstream_a):
    config = {"routes": [route("/svc", upstream_a.url, upstream={"timeout": "300ms"})]}
    with running_gateway(config) as port:
        started = time.monotonic()
        res = send(port, "GET", "/svc/slow?delay=3")
        elapsed = time.monotonic() - started
    assert res.status == 504
    assert res.json()["error"] == "gateway_timeout"
    assert elapsed < 2


def test_global_timeout_applies_when_route_has_none(upstream_a):
    config = {"gateway": {"global_timeout": "300ms"}, "routes": [route("/svc", upstream_a.url)]}
    with running_gateway(config) as port:
        assert send(port, "GET", "/svc/slow?delay=3").status == 504


def test_route_timeout_overrides_global(upstream_a):
    config = {
        "gateway": {"global_timeout": "200ms"},
        "routes": [route("/svc", upstream_a.url, upstream={"timeout": "5s"})],
    }
    with running_gateway(config) as port:
        assert send(port, "GET", "/svc/slow?delay=0.5").status == 200


def test_timeout_is_a_total_deadline_not_per_read(upstream_a):
    # Each piece arrives well within the timeout, but the whole body takes ~1.2s.
    config = {"routes": [route("/svc", upstream_a.url, upstream={"timeout": "500ms"})]}
    with running_gateway(config) as port:
        started = time.monotonic()
        res = send(port, "GET", "/svc/drip?chunks=6&interval=0.2")
        elapsed = time.monotonic() - started
    assert res.status == 504
    assert elapsed < 1.1


def test_slow_upstream_does_not_block_other_requests(upstream_a):
    config = {"routes": [route("/svc", upstream_a.url)]}
    with running_gateway(config) as port:
        slow = [threading.Thread(target=send, args=(port, "GET", "/svc/slow?delay=1.5")) for _ in range(5)]
        for t in slow:
            t.start()
        time.sleep(0.1)
        started = time.monotonic()
        assert send(port, "GET", "/health").status == 200
        assert send(port, "GET", "/svc/fast").status == 200
        assert time.monotonic() - started < 0.5
        for t in slow:
            t.join()


def test_connect_honours_total_deadline_across_addresses(monkeypatch):
    # Regression: socket.create_connection applies the timeout to *each* address,
    # so a host resolving to two black-holed addresses took 2x the route timeout.
    import socket as socket_mod

    from gatewaykit import proxy

    blackholes = [(socket_mod.AF_INET, socket_mod.SOCK_STREAM, 6, "", ("10.255.255.1", 81))] * 3
    monkeypatch.setattr(proxy.socket, "getaddrinfo", lambda *a, **k: blackholes)
    connect = proxy._connector(time.monotonic() + 0.4)
    started = time.monotonic()
    with pytest.raises(OSError):  # TimeoutError, or "unreachable" on networks that reject fast
        connect(("upstream.example", 81))
    assert time.monotonic() - started < 0.8


# --- upstream failures --------------------------------------------------------------


def test_unreachable_upstream_returns_502(dead_upstream_url):
    config = {"routes": [route("/svc", dead_upstream_url)]}
    with running_gateway(config) as port:
        res = send(port, "GET", "/svc")
        # The gateway itself stays healthy.
        assert send(port, "GET", "/health").status == 200
    assert res.status == 502
    assert res.json()["error"] == "bad_gateway"


def test_upstream_closing_connection_returns_502(upstream_a):
    config = {"routes": [route("/svc", upstream_a.url)]}
    with running_gateway(config) as port:
        assert send(port, "GET", "/svc/drop").status == 502


def test_upstream_error_status_is_not_rewritten(upstream_a):
    config = {"routes": [route("/svc", upstream_a.url)]}
    with running_gateway(config) as port:
        res = send(port, "GET", "/svc/status/502")
    assert res.status == 502
    assert res.json()["upstream"] == "upstream-a"  # the upstream's body, not a gateway error
