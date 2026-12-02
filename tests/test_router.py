import pytest

from gatewaykit.config import parse_config
from gatewaykit.router import MethodNotAllowed, RouteNotFound, Router


def make_router(*routes):
    cfg = parse_config(
        {"routes": [{"path": p, "methods": m, "upstream": {"url": "http://localhost:1"}} for p, m in routes]}
    )
    return Router(cfg.routes)


def test_exact_and_nested_paths_match():
    router = make_router(("/api/users", ["GET"]))
    assert router.resolve("GET", "/api/users").path == "/api/users"
    assert router.resolve("GET", "/api/users/42/orders").path == "/api/users"


def test_prefix_must_end_on_segment_boundary():
    router = make_router(("/api/users", ["GET"]))
    with pytest.raises(RouteNotFound):
        router.resolve("GET", "/api/usersettings")


def test_longest_prefix_wins_regardless_of_config_order():
    router = make_router(("/api", ["GET"]), ("/api/users", ["POST"]))
    assert router.resolve("POST", "/api/users/1").path == "/api/users"
    assert router.resolve("GET", "/api/other").path == "/api"


def test_method_not_allowed_reports_allowed_methods():
    router = make_router(("/api/products", ["GET", "HEAD"]))
    with pytest.raises(MethodNotAllowed) as exc:
        router.resolve("POST", "/api/products/1")
    assert exc.value.allowed == ["GET", "HEAD"]


def test_root_route_is_catch_all():
    router = make_router(("/", ["GET"]), ("/api", ["GET"]))
    assert router.resolve("GET", "/anything").path == "/"
    assert router.resolve("GET", "/api/x").path == "/api"


def test_no_match():
    router = make_router(("/api", ["GET"]))
    with pytest.raises(RouteNotFound):
        router.resolve("GET", "/")
