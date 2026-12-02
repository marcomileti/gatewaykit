"""API key authentication, end to end. Rejected requests must never reach the upstream."""

import pytest

from mock_upstream import start_mock_upstream
from tests.conftest import running_gateway, send

KEYS = ["key-one", "key-two"]


@pytest.fixture
def upstream():
    server = start_mock_upstream(name="protected")
    yield server
    server.stop()


@pytest.fixture
def gateway(upstream):
    config = {
        "routes": [
            {
                "path": "/secure",
                "methods": ["GET", "POST"],
                "upstream": {"url": upstream.url},
                "auth": {"type": "api_key", "header": "X-Custom-Key", "keys": KEYS},
            },
            {"path": "/open", "methods": ["GET"], "upstream": {"url": upstream.url}},
        ]
    }
    with running_gateway(config) as port:
        yield port


@pytest.mark.parametrize(
    "headers, message",
    [
        ({}, "missing API key in X-Custom-Key header"),
        ({"X-Custom-Key": ""}, "missing API key in X-Custom-Key header"),
        ({"X-Custom-Key": "wrong"}, "invalid API key"),
        ({"X-Custom-Key": "key-one "}, "invalid API key"),
        ({"X-Custom-Key": "KEY-ONE"}, "invalid API key"),
        ({"X-API-Key": "key-one"}, "missing API key in X-Custom-Key header"),  # header name comes from config
    ],
)
def test_rejected_requests_get_401_and_never_reach_upstream(gateway, upstream, headers, message):
    before = upstream.request_count
    res = send(gateway, "GET", "/secure/data", headers=headers)
    assert res.status == 401
    assert res.json() == {"error": "unauthorized", "message": message}
    assert upstream.request_count == before


@pytest.mark.parametrize("key", KEYS)
def test_every_configured_key_is_accepted(gateway, key):
    res = send(gateway, "POST", "/secure/data", body=b"payload", headers={"X-Custom-Key": key})
    assert res.status == 200
    assert res.json()["body"] == "payload"


def test_header_name_is_case_insensitive(gateway):
    assert send(gateway, "GET", "/secure", headers={"x-custom-key": "key-two"}).status == 200


def test_api_key_is_not_forwarded_upstream(gateway):
    echo = send(gateway, "GET", "/secure", headers={"X-Custom-Key": "key-one", "X-Other": "kept"}).json()
    lowered = {k.lower() for k in echo["headers"]}
    assert "x-custom-key" not in lowered
    assert echo["headers"]["X-Other"] == "kept"


def test_routes_without_auth_are_unaffected(gateway):
    assert send(gateway, "GET", "/open").status == 200


def test_method_and_routing_checks_come_before_auth(gateway):
    # 405/404 are decided by the router, so they don't leak whether auth would pass.
    assert send(gateway, "DELETE", "/secure").status == 405
    assert send(gateway, "GET", "/nothing").status == 404
