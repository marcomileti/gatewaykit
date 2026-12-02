"""API key authentication, end to end. Rejected requests must never reach the upstream."""

import http.client
import json

import pytest

from gatewaykit.config import AuthConfig
from gatewaykit.middleware.auth import ApiKeyAuth
from gatewaykit.pipeline import Request, Response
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
    # RFC 9110 requires a challenge on every 401; it names the configured header.
    assert res.headers.get_all("WWW-Authenticate") == ['ApiKey header="X-Custom-Key"']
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
    res = send(gateway, "GET", "/open")
    assert res.status == 200
    assert "WWW-Authenticate" not in res.headers


def test_successful_requests_carry_no_challenge(gateway):
    res = send(gateway, "GET", "/secure", headers={"X-Custom-Key": "key-one"})
    assert res.status == 200
    assert "WWW-Authenticate" not in res.headers


def test_duplicate_key_headers_are_all_stripped(gateway, upstream):
    # http.client can't send a repeated header via a dict, so build the request by hand.
    conn = http.client.HTTPConnection("127.0.0.1", gateway, timeout=10)
    try:
        conn.putrequest("GET", "/secure")
        conn.putheader("X-Custom-Key", "key-one")
        conn.putheader("x-custom-key", "something-else")
        conn.endheaders()
        res = conn.getresponse()
        echo = json.loads(res.read())
    finally:
        conn.close()
    assert res.status == 200  # the first value decides
    assert "x-custom-key" not in {k.lower() for k in echo["headers"]}


def test_challenge_quotes_the_header_name():
    auth = ApiKeyAuth(AuthConfig(type="api_key", header='Odd"Name\\', keys=frozenset({"k"})))
    res = auth(Request("GET", "/", "", [], b"", "10.0.0.1", 0.0), lambda r: Response(200))
    assert res.status == 401
    assert dict(res.headers)["WWW-Authenticate"] == 'ApiKey header="Odd\\"Name\\\\"'


def test_method_and_routing_checks_come_before_auth(gateway):
    # 405/404 are decided by the router, so they don't leak whether auth would pass.
    assert send(gateway, "DELETE", "/secure").status == 405
    assert send(gateway, "GET", "/nothing").status == 404
