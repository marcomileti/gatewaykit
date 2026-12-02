"""End-to-end against the supplied gateway.yaml, with mocks on the ports it names.

Upstream ports are read from the config rather than hardcoded. The gateway
itself binds an ephemeral port so tests don't collide with anything on 8080.
"""

import time
from pathlib import Path

import pytest

from gatewaykit.config import load_config
from mock_upstream import start_mock_upstream
from tests.conftest import running_gateway, send

CONFIG_PATH = Path(__file__).resolve().parent.parent / "gateway.yaml"


@pytest.fixture(scope="module")
def config():
    return load_config(CONFIG_PATH)


@pytest.fixture(scope="module")
def upstreams(config):
    ports = sorted({t.port for r in config.routes for t in r.upstream.targets})
    started = []
    try:
        for port in ports:
            try:
                started.append(start_mock_upstream(port, host="::"))
            except OSError as exc:
                pytest.skip(f"upstream port {port} from gateway.yaml is unavailable: {exc}")
        yield {s.port: s for s in started}
    finally:
        for s in started:
            s.stop()


@pytest.fixture(scope="module")
def gateway(config, upstreams):
    with running_gateway(config) as port:
        yield port


def test_config_port_is_8080(config):
    assert config.port == 8080


def test_health(gateway):
    res = send(gateway, "GET", "/health")
    assert res.status == 200
    assert res.json()["status"] == "healthy"


def test_users_route_proxies_without_stripping(gateway):
    res = send(gateway, "GET", "/api/users/7?active=1")
    assert res.status == 200
    echo = res.json()
    assert echo["upstream"] == "upstream-3001"
    assert echo["path"] == "/api/users/7"
    assert echo["query"] == "active=1"


def test_orders_accepts_put(gateway):
    res = send(gateway, "PUT", "/api/orders/1", body=b'{"qty": 2}')
    assert res.json()["upstream"] == "upstream-3002"
    assert res.json()["body"] == '{"qty": 2}'


def test_products_strips_prefix(config, gateway):
    echo = send(gateway, "GET", "/api/products/123").json()
    assert echo["path"] == "/123"
    # /api/products is load-balanced, and this module shares one gateway (and its
    # balancer position) across tests, so which target answers depends on what ran
    # before. Only require one of the route's own targets; the 3:1 weighting is
    # covered by test_load_balancing.py.
    products = next(r for r in config.routes if r.path == "/api/products")
    assert echo["upstream"] in {f"upstream-{t.port}" for t in products.upstream.targets}


def test_legacy_strips_prefix(gateway):
    echo = send(gateway, "GET", "/api/legacy/v1/data?page=2").json()
    assert (echo["upstream"], echo["path"], echo["query"]) == ("upstream-3005", "/v1/data", "page=2")


def test_orders_route_timeout_is_5s_not_global_30s(config):
    orders = next(r for r in config.routes if r.path == "/api/orders")
    assert config.timeout_for(orders) == 5.0


def test_method_filtering(gateway):
    res = send(gateway, "POST", "/api/products")
    assert res.status == 405
    assert res.headers["Allow"] == "GET"
    assert send(gateway, "DELETE", "/api/users").status == 405


def test_unmatched_routes_404(gateway):
    assert send(gateway, "GET", "/api/unknown").status == 404
    assert send(gateway, "GET", "/").status == 404


def test_users_sliding_window_limit_of_30(config, upstreams):
    with running_gateway(config) as port:  # fresh gateway: fresh limiter state
        statuses = [send(port, "GET", "/api/users").status for _ in range(33)]
    assert statuses == [200] * 30 + [429] * 3


def test_orders_fixed_window_limit_of_10(config, upstreams):
    orders = next(r for r in config.routes if r.path == "/api/orders")
    window = orders.rate_limit.window
    # Fixed windows are aligned to multiples of the window on the monotonic clock.
    # Start the burst well clear of a boundary so it can't straddle two windows.
    if time.monotonic() % window > window - 2:
        time.sleep(window - time.monotonic() % window + 0.05)
    with running_gateway(config) as port:
        statuses = [send(port, "GET", "/api/orders").status for _ in range(12)]
        rejected = send(port, "GET", "/api/orders")
    assert statuses == [200] * 10 + [429] * 2
    assert 1 <= int(rejected.headers["Retry-After"]) <= window


def test_products_uses_global_default_limit(config):
    products = next(r for r in config.routes if r.path == "/api/products")
    assert products.rate_limit is None
    assert config.rate_limit_for(products).requests == 100


def test_internal_requires_api_key(gateway, upstreams):
    before = upstreams[3006].request_count
    assert send(gateway, "GET", "/api/internal").status == 401
    assert send(gateway, "GET", "/api/internal", headers={"X-API-Key": "sk_live_nope"}).status == 401
    assert upstreams[3006].request_count == before  # never reached the protected upstream

    for key in ("sk_live_abc123", "sk_live_def456"):
        res = send(gateway, "GET", "/api/internal/report", headers={"X-API-Key": key})
        assert res.status == 200
        assert res.json()["upstream"] == "upstream-3006"
        # Case-insensitive: a regression forwarding the key as "x-api-key" must still fail.
        assert "x-api-key" not in {name.lower() for name in res.json()["headers"]}
