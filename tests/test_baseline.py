"""Core requirements: health, proxying, 404, 405, and HTTP message handling."""

import http.client
import socket

import pytest

from tests.conftest import running_gateway, send


@pytest.fixture
def gateway(upstream_a):
    config = {
        "gateway": {"port": 8080},
        "routes": [
            {"path": "/things", "methods": ["GET", "POST", "PUT", "HEAD"], "upstream": {"url": upstream_a.url}},
            {"path": "/readonly", "methods": ["GET"], "upstream": {"url": upstream_a.url}},
        ],
    }
    with running_gateway(config) as port:
        yield port


# --- /health --------------------------------------------------------------------


def test_health(gateway):
    res = send(gateway, "GET", "/health")
    assert res.status == 200
    assert res.headers["Content-Type"] == "application/json"
    body = res.json()
    assert body["status"] == "healthy"
    assert isinstance(body["uptime_seconds"], int) and body["uptime_seconds"] >= 0


def test_health_wins_over_catch_all_route(upstream_a):
    config = {"routes": [{"path": "/", "methods": ["GET"], "upstream": {"url": upstream_a.url}}]}
    with running_gateway(config) as port:
        assert send(port, "GET", "/health").json()["status"] == "healthy"
        assert send(port, "GET", "/other").json()["upstream"] == "upstream-a"


# --- routing --------------------------------------------------------------------


def test_unmatched_route_returns_404(gateway):
    res = send(gateway, "GET", "/nope")
    assert res.status == 404
    assert res.json()["error"] == "not_found"


def test_partial_segment_is_not_a_match(gateway):
    assert send(gateway, "GET", "/thingsandstuff").status == 404


def test_wrong_method_returns_405_with_allow_header(gateway):
    res = send(gateway, "POST", "/readonly")
    assert res.status == 405
    assert res.headers["Allow"] == "GET"
    assert res.json()["error"] == "method_not_allowed"


def test_dot_segments_rejected(gateway):
    assert send(gateway, "GET", "/things/../readonly").status == 400


# --- proxying -------------------------------------------------------------------


def test_get_is_forwarded_with_path_and_query(gateway):
    res = send(gateway, "GET", "/things/42?expand=true&x=%20y")
    assert res.status == 200
    echo = res.json()
    assert echo["method"] == "GET"
    assert echo["path"] == "/things/42"
    assert echo["query"] == "expand=true&x=%20y"
    assert res.headers["X-Upstream"] == "upstream-a"


def test_post_body_and_headers_are_forwarded(gateway, upstream_a):
    res = send(
        gateway,
        "POST",
        "/things",
        body=b'{"name": "widget"}',
        headers={"Content-Type": "application/json", "X-Custom": "abc"},
    )
    echo = res.json()
    assert echo["body"] == '{"name": "widget"}'
    assert echo["headers"]["X-Custom"] == "abc"
    assert echo["headers"]["Content-Length"] == str(len(b'{"name": "widget"}'))
    assert echo["headers"]["Host"] == f"127.0.0.1:{upstream_a.port}"
    assert echo["headers"]["X-Forwarded-For"] == "127.0.0.1"
    assert echo["headers"]["X-Forwarded-Host"].startswith("127.0.0.1:")


def test_existing_forwarded_for_is_appended(gateway):
    echo = send(gateway, "GET", "/things", headers={"X-Forwarded-For": "10.0.0.1"}).json()
    assert echo["headers"]["X-Forwarded-For"] == "10.0.0.1, 127.0.0.1"


def test_hop_by_hop_headers_not_forwarded(gateway):
    echo = send(
        gateway, "GET", "/things", headers={"Connection": "keep-alive, X-Secret", "X-Secret": "s", "Keep-Alive": "5"}
    ).json()
    assert "X-Secret" not in echo["headers"]
    assert "Keep-Alive" not in echo["headers"]


def test_upstream_status_and_body_passed_through(gateway):
    res = send(gateway, "GET", "/things/status/418")
    assert res.status == 418
    assert res.json()["status"] == 418


def test_upstream_5xx_passed_through_unchanged(gateway):
    assert send(gateway, "GET", "/things/status/503").status == 503


def test_duplicate_response_headers_preserved(gateway):
    res = send(gateway, "GET", "/things/cookies")
    assert res.headers.get_all("Set-Cookie") == ["a=1", "b=2"]


def test_chunked_upstream_response_is_reframed(gateway):
    res = send(gateway, "GET", "/things/chunked")
    assert res.json() == {"chunked": True}
    assert res.headers["Content-Length"] == str(len(res.body))
    assert "Transfer-Encoding" not in res.headers


def test_chunked_request_body_is_forwarded_with_length(gateway):
    conn = http.client.HTTPConnection("127.0.0.1", gateway, timeout=10)
    try:
        conn.request("POST", "/things", body=iter([b"hello ", b"world"]), encode_chunked=True)
        echo = __import__("json").loads(conn.getresponse().read())
    finally:
        conn.close()
    assert echo["body"] == "hello world"
    assert echo["headers"]["Content-Length"] == "11"
    assert "Transfer-Encoding" not in echo["headers"]


def test_head_request_has_length_but_no_body(gateway):
    conn = http.client.HTTPConnection("127.0.0.1", gateway, timeout=10)
    try:
        conn.request("HEAD", "/things")
        resp = conn.getresponse()
        assert resp.status == 200
        assert int(resp.headers["Content-Length"]) > 0
        assert resp.read() == b""
        # The connection is still usable, so framing was correct.
        conn.request("GET", "/health")
        assert conn.getresponse().status == 200
    finally:
        conn.close()


def test_keep_alive_connection_serves_multiple_requests(gateway):
    conn = http.client.HTTPConnection("127.0.0.1", gateway, timeout=10)
    try:
        for i in range(3):
            conn.request("PUT", f"/things/{i}", body=b"x" * i)
            resp = conn.getresponse()
            assert resp.status == 200
            assert __import__("json").loads(resp.read())["path"] == f"/things/{i}"
    finally:
        conn.close()


def test_conflicting_framing_headers_rejected(gateway):
    with socket.create_connection(("127.0.0.1", gateway), timeout=5) as s:
        s.sendall(
            b"POST /things HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n"
        )
        reply = s.recv(4096)
    assert reply.startswith(b"HTTP/1.1 400")
    assert b"Connection: close" in reply


def test_invalid_content_length_rejected(gateway):
    with socket.create_connection(("127.0.0.1", gateway), timeout=5) as s:
        s.sendall(b"POST /things HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n")
        assert s.recv(4096).startswith(b"HTTP/1.1 400")


def test_default_bind_accepts_ipv4_and_ipv6(upstream_a):
    # Regression: an IPv4-only listener made "localhost" clients stall ~2s on Windows.
    from gatewaykit.config import parse_config
    from gatewaykit.gateway import Gateway
    from gatewaykit.server import create_server

    if not socket.has_ipv6:
        pytest.skip("no IPv6 on this host")
    config = parse_config({"routes": [{"path": "/x", "methods": ["GET"], "upstream": {"url": upstream_a.url}}]})
    server = create_server(Gateway(config), None, 0)
    import threading

    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        if server.address_family != socket.AF_INET6:
            pytest.skip("dual-stack bind unavailable on this host")
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            with socket.socket(family) as s:
                s.settimeout(2)
                s.connect((host, server.port))
                s.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                assert s.recv(4096).startswith(b"HTTP/1.1 200")
    finally:
        server.shutdown()
        server.server_close()


def test_oversized_body_rejected(gateway, monkeypatch):
    import gatewaykit.server

    monkeypatch.setattr(gatewaykit.server, "MAX_BODY_BYTES", 10)
    assert send(gateway, "POST", "/things", body=b"x" * 11).status == 413
