"""Config loading and validation: the supplied file loads, malformed files fail fast."""

import logging
from pathlib import Path

import pytest

from gatewaykit.config import ConfigError, load_config, parse_config, parse_duration

SUPPLIED_CONFIG = Path(__file__).resolve().parent.parent / "gateway.yaml"


def minimal(**route_overrides):
    route = {"path": "/svc", "methods": ["GET"], "upstream": {"url": "http://localhost:9001"}}
    route.update(route_overrides)
    return {"gateway": {"port": 8080}, "routes": [route]}


# --- supplied config ------------------------------------------------------------


def test_supplied_config_loads_completely():
    cfg = load_config(SUPPLIED_CONFIG)

    assert cfg.port == 8080
    assert cfg.global_timeout == 30.0
    assert cfg.global_rate_limit.requests == 100
    assert cfg.global_rate_limit.strategy == "fixed_window"
    assert [r.path for r in cfg.routes] == [
        "/api/users",
        "/api/orders",
        "/api/products",
        "/api/legacy",
        "/api/internal",
    ]

    users, orders, products, legacy, internal = cfg.routes
    assert users.methods == {"GET", "POST"}
    assert users.rate_limit.strategy == "sliding_window"
    assert cfg.timeout_for(users) == 30.0
    assert cfg.timeout_for(orders) == 5.0
    assert orders.rate_limit.window == 10.0
    assert products.strip_prefix is True
    assert [(t.port, t.weight) for t in products.upstream.targets] == [(3003, 3), (3004, 1)]
    assert products.upstream.balance == "weighted_round_robin"
    assert cfg.rate_limit_for(products) == cfg.global_rate_limit
    assert internal.auth.header == "X-API-Key"
    assert internal.auth.keys == {"sk_live_abc123", "sk_live_def456"}

    # Unsupported sections are kept, not dropped or rejected.
    assert set(orders.unsupported) == {"retry"}
    assert set(products.unsupported) == {"health_check"}
    assert set(legacy.unsupported) == {"request_transform", "response_transform"}
    assert set(internal.unsupported) == {"circuit_breaker"}


# --- durations ------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, seconds",
    [("30s", 30.0), ("500ms", 0.5), ("1m", 60.0), ("1h", 3600.0), ("1.5s", 1.5), (2, 2.0)],
)
def test_parse_duration(raw, seconds):
    assert parse_duration(raw, "x") == seconds


@pytest.mark.parametrize("raw", ["30", "abc", "-1s", "0s", "", None, True, [1]])
def test_parse_duration_rejects_invalid(raw):
    with pytest.raises(ConfigError, match="^x:"):
        parse_duration(raw, "x")


# --- defaults -------------------------------------------------------------------


def test_defaults_when_optional_fields_missing():
    cfg = parse_config({"routes": minimal()["routes"]})
    assert cfg.port == 8080
    assert cfg.global_timeout == 30.0
    assert cfg.global_rate_limit is None
    route = cfg.routes[0]
    assert route.strip_prefix is False
    assert route.rate_limit is None and route.auth is None
    assert cfg.rate_limit_for(route) is None


def test_methods_are_normalised_and_trailing_slash_stripped():
    cfg = parse_config(minimal(path="/svc/", methods=["get", "Post"]))
    assert cfg.routes[0].path == "/svc"
    assert cfg.routes[0].methods == {"GET", "POST"}


def test_upstream_url_with_base_path():
    cfg = parse_config(minimal(upstream={"url": "http://example.internal:8000/v2/"}))
    target = cfg.routes[0].upstream.targets[0]
    assert (target.host, target.port, target.base_path) == ("example.internal", 8000, "/v2")


@pytest.mark.parametrize("header", ["X-API-Key", "Authorization", "x_custom.key", "X-Key~1"])
def test_valid_auth_header_names_accepted(header):
    cfg = parse_config(minimal(auth={"type": "api_key", "header": header, "keys": ["k"]}))
    assert cfg.routes[0].auth.header == header


def test_rate_limit_null_inherits_global_limit():
    # `rate_limit: null` means "not set", same as omitting it: the route falls back
    # to global_rate_limit. There is no per-route "unlimited" override.
    data = minimal(rate_limit=None)
    data["gateway"]["global_rate_limit"] = {"requests": 7, "window": "1m"}
    cfg = parse_config(data)
    route = cfg.routes[0]
    assert route.rate_limit is None
    assert cfg.rate_limit_for(route) == cfg.global_rate_limit
    assert cfg.rate_limit_for(route).requests == 7


def test_unknown_keys_warn_but_load(caplog):
    data = minimal(surprise=True)
    with caplog.at_level(logging.WARNING):
        parse_config(data)
    assert "unknown key 'surprise'" in caplog.text


# --- malformed configs ----------------------------------------------------------


@pytest.mark.parametrize(
    "data, location",
    [
        (None, "config"),
        ([], "config"),
        ({"gateway": {}}, "routes"),
        ({"routes": []}, "routes"),
        ({"gateway": {"port": "8080"}, "routes": minimal()["routes"]}, "gateway.port"),
        ({"gateway": {"port": 70000}, "routes": minimal()["routes"]}, "gateway.port"),
        ({"gateway": {"global_timeout": "soon"}, "routes": minimal()["routes"]}, "gateway.global_timeout"),
        (minimal(path="svc"), r"routes\[0\].path"),
        (minimal(path="/a//b"), r"routes\[0\].path"),
        (minimal(path="/a/../b"), r"routes\[0\].path"),
        (minimal(path="/a/%69"), r"routes\[0\].path"),
        (minimal(path="/a\\b"), r"routes\[0\].path"),
        (minimal(path=None), r"routes\[0\].path"),
        (minimal(methods=[]), r"routes\[0\].methods"),
        (minimal(methods=["FETCH"]), r"routes\[0\].methods\[0\]"),
        (minimal(strip_prefix="yes"), r"routes\[0\].strip_prefix"),
        (minimal(upstream=None), r"routes\[0\].upstream"),
        (minimal(upstream={}), r"routes\[0\].upstream"),
        (minimal(upstream={"url": "localhost:9001"}), r"routes\[0\].upstream.url"),
        (minimal(upstream={"url": "http://a:1", "targets": []}), r"routes\[0\].upstream"),
        (minimal(upstream={"targets": [{"url": "http://a:1", "weight": 0}]}), r"targets\[0\].weight"),
        (minimal(upstream={"url": "http://a:1", "balance": "random"}), r"upstream.balance"),
        (minimal(upstream={"url": "http://a:1", "timeout": "5x"}), r"upstream.timeout"),
        (minimal(rate_limit={"requests": 0, "window": "1s"}), r"rate_limit.requests"),
        (minimal(rate_limit={"requests": 5, "window": "1s", "strategy": "leaky"}), r"rate_limit.strategy"),
        (minimal(rate_limit={"requests": 5, "window": "1s", "per": "user"}), r"rate_limit.per"),
        (minimal(rate_limit={"requests": 5}), r"rate_limit.window"),
        (minimal(auth={"type": "jwt", "header": "A", "keys": ["k"]}), r"auth.type"),
        (minimal(auth={"type": "api_key", "header": "A", "keys": []}), r"auth.keys"),
        (minimal(auth={"type": "api_key", "header": "X API Key", "keys": ["k"]}), r"auth.header"),
        (minimal(auth={"type": "api_key", "header": "X-Key:", "keys": ["k"]}), r"auth.header"),
        (minimal(auth={"type": "api_key", "header": "X-Kéy", "keys": ["k"]}), r"auth.header"),
        (minimal(auth={"type": "api_key", "header": "X-Key\r\nEvil", "keys": ["k"]}), r"auth.header"),
        (minimal(auth={"type": "api_key", "header": "", "keys": ["k"]}), r"auth.header"),
        (minimal(retry="always"), r"routes\[0\].retry"),
    ],
)
def test_malformed_config_reports_location(data, location):
    with pytest.raises(ConfigError, match=location):
        parse_config(data)


def test_duplicate_route_paths_rejected():
    data = minimal()
    data["routes"].append(dict(data["routes"][0]))
    with pytest.raises(ConfigError, match="duplicate"):
        parse_config(data)


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(tmp_path / "nope.yaml")


def test_invalid_yaml(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("routes: [\n  - path: /x\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(bad)
