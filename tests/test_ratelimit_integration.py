"""Rate limiting over real sockets: concurrency, defaults vs overrides, upstream isolation.

Windows are long (1h) wherever an exact count is asserted, so a fixed window
can't roll over mid-burst and make the test flaky.
"""

import http.client
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mock_upstream import start_mock_upstream
from tests.conftest import running_gateway, send


@pytest.fixture
def upstream():
    server = start_mock_upstream(name="limited")
    yield server
    server.stop()


def fire_concurrently(port, path, n, headers=None):
    """Send n GETs released together by a barrier; return all n statuses.

    An exception in a worker thread is otherwise only printed, so a failed
    request would simply be missing from the results and an assertion such as
    ``set(statuses) == {200}`` could still pass. Worker errors are collected
    and re-raised here, and the result count is checked.
    """
    barrier = threading.Barrier(n)
    statuses, errors, lock = [], [], threading.Lock()

    def record_error(exc):
        with lock:
            errors.append(exc)

    def worker():
        try:
            barrier.wait(timeout=30)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the calling thread
            record_error(exc)
            # Release the others rather than leave them waiting for a thread that died.
            # Only here: aborting after the barrier has tripped would also break
            # threads that were released but have not yet returned from wait().
            barrier.abort()
            return
        try:
            status = send(port, "GET", path, headers=headers, timeout=30).status
        except BaseException as exc:  # noqa: BLE001 - re-raised in the calling thread
            record_error(exc)
        else:
            with lock:
                statuses.append(status)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a request worker did not finish"
    if errors:
        # Prefer a real failure over the BrokenBarrierError it causes in the other workers.
        first = next((e for e in errors if not isinstance(e, threading.BrokenBarrierError)), errors[0])
        raise AssertionError(f"{len(errors)} of {n} concurrent requests failed: {first!r}") from first
    assert len(statuses) == n, f"expected {n} results, got {len(statuses)}"
    return statuses


@pytest.mark.parametrize("strategy", ["fixed_window", "sliding_window"])
def test_50_concurrent_requests_admit_exactly_the_limit(upstream, strategy):
    config = {
        "routes": [
            {
                "path": "/limited",
                "methods": ["GET"],
                "upstream": {"url": upstream.url},
                "rate_limit": {"requests": 10, "window": "1h", "strategy": strategy, "per": "ip"},
            }
        ]
    }
    with running_gateway(config) as port:
        statuses = fire_concurrently(port, "/limited", 50)
    assert statuses.count(200) == 10
    assert statuses.count(429) == 40
    assert upstream.request_count == 10  # rejected requests never reached the upstream


def test_global_default_applies_and_route_override_replaces_it(upstream):
    config = {
        "gateway": {"global_rate_limit": {"requests": 4, "window": "1h", "strategy": "fixed_window", "per": "ip"}},
        "routes": [
            {"path": "/default-a", "methods": ["GET"], "upstream": {"url": upstream.url}},
            {"path": "/default-b", "methods": ["GET"], "upstream": {"url": upstream.url}},
            {
                "path": "/override",
                "methods": ["GET"],
                "upstream": {"url": upstream.url},
                "rate_limit": {"requests": 2, "window": "1h", "strategy": "sliding_window", "per": "ip"},
            },
            {
                "path": "/generous",
                "methods": ["GET"],
                "upstream": {"url": upstream.url},
                "rate_limit": {"requests": 6, "window": "1h", "strategy": "fixed_window", "per": "ip"},
            },
        ],
    }
    with running_gateway(config) as port:
        statuses = lambda path, n: [send(port, "GET", path).status for _ in range(n)]  # noqa: E731
        assert statuses("/default-a", 5) == [200] * 4 + [429]
        # Each route has its own bucket, even when both use the global default.
        assert statuses("/default-b", 5) == [200] * 4 + [429]
        # An override can be stricter or looser than the global default.
        assert statuses("/override", 3) == [200, 200, 429]
        assert statuses("/generous", 7) == [200] * 6 + [429]


def test_no_rate_limit_configured_means_unlimited(upstream):
    config = {"routes": [{"path": "/free", "methods": ["GET"], "upstream": {"url": upstream.url}}]}
    with running_gateway(config) as port:
        assert set(fire_concurrently(port, "/free", 30)) == {200}


def test_429_response_shape_and_connection_reuse(upstream):
    config = {
        "routes": [
            {
                "path": "/one",
                "methods": ["GET"],
                "upstream": {"url": upstream.url},
                "rate_limit": {"requests": 1, "window": "30s", "strategy": "sliding_window", "per": "ip"},
            }
        ]
    }
    with running_gateway(config) as port:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", "/one")
            first = conn.getresponse()
            first.read()
            conn.request("GET", "/one")  # same keep-alive connection
            second = conn.getresponse()
            body = second.read()
        finally:
            conn.close()
    assert first.status == 200
    assert first.headers["X-RateLimit-Limit"] == "1"
    assert first.headers["X-RateLimit-Remaining"] == "0"
    assert second.status == 429
    assert 1 <= int(second.headers["Retry-After"]) <= 30
    assert b'"error": "rate_limited"' in body


def test_invalid_api_keys_count_against_the_limit(upstream):
    config = {
        "routes": [
            {
                "path": "/secure",
                "methods": ["GET"],
                "upstream": {"url": upstream.url},
                "auth": {"type": "api_key", "header": "X-API-Key", "keys": ["good"]},
                "rate_limit": {"requests": 3, "window": "1h", "strategy": "fixed_window", "per": "ip"},
            }
        ]
    }
    with running_gateway(config) as port:
        guesses = [send(port, "GET", "/secure", headers={"X-API-Key": f"guess{i}"}).status for i in range(3)]
        assert guesses == [401, 401, 401]
        # Budget exhausted by the guesses: even the right key is throttled now.
        assert send(port, "GET", "/secure", headers={"X-API-Key": "good"}).status == 429
    assert upstream.request_count == 0


def test_unauthenticated_traffic_cannot_drain_a_global_bucket(upstream):
    # Regression: with per: global and rate limiting before auth, anyone without
    # a key could exhaust the one shared bucket and lock out every real client.
    config = {
        "routes": [
            {
                "path": "/secure",
                "methods": ["GET"],
                "upstream": {"url": upstream.url},
                "auth": {"type": "api_key", "header": "X-API-Key", "keys": ["good"]},
                "rate_limit": {"requests": 3, "window": "1h", "strategy": "sliding_window", "per": "global"},
            }
        ]
    }
    with running_gateway(config) as port:
        attacks = [send(port, "GET", "/secure", headers={"X-API-Key": f"bad{i}"}).status for i in range(20)]
        assert set(attacks) == {401}
        legit = [send(port, "GET", "/secure", headers={"X-API-Key": "good"}).status for _ in range(4)]
    assert legit == [200, 200, 200, 429]  # the global budget is spent only by authenticated calls
    assert upstream.request_count == 3


def test_ipv4_and_ipv6_clients_get_separate_budgets(upstream):
    import socket

    from gatewaykit.config import parse_config
    from gatewaykit.gateway import Gateway
    from gatewaykit.server import create_server

    if not socket.has_ipv6:
        pytest.skip("no IPv6 on this host")
    config = parse_config(
        {
            "routes": [
                {
                    "path": "/x",
                    "methods": ["GET"],
                    "upstream": {"url": upstream.url},
                    "rate_limit": {"requests": 1, "window": "1h", "strategy": "fixed_window", "per": "ip"},
                }
            ]
        }
    )
    server = create_server(Gateway(config), None, 0)
    if server.address_family != socket.AF_INET6:
        server.server_close()
        pytest.skip("dual-stack bind unavailable")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    def status(host):
        conn = http.client.HTTPConnection(host, server.port, timeout=5)
        try:
            conn.request("GET", "/x")
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    try:
        v4_status, v4_body = status("127.0.0.1")
        assert v4_status == 200
        # The IPv4 client is seen as 127.0.0.1, not ::ffff:127.0.0.1.
        assert b'"X-Forwarded-For": "127.0.0.1"' in v4_body
        assert status("127.0.0.1")[0] == 429
        assert status("::1")[0] == 200
    finally:
        server.shutdown()
        server.server_close()


# --- concurrency helper -----------------------------------------------------------


def test_fire_concurrently_reports_failed_workers(monkeypatch):
    # Regression: worker exceptions used to vanish, so a burst where most requests
    # crashed could still satisfy set(statuses) == {200}.
    real_send, calls, lock = send, [], threading.Lock()

    def flaky_send(*args, **kwargs):
        with lock:
            calls.append(None)
            nth = len(calls)
        if nth % 2 == 0:
            raise ConnectionResetError("simulated failure")
        return real_send(*args, **kwargs)

    config = {"routes": [{"path": "/free", "methods": ["GET"], "upstream": {"url": "http://127.0.0.1:9"}}]}
    with running_gateway(config) as port:
        monkeypatch.setitem(globals(), "send", flaky_send)
        with pytest.raises(AssertionError, match=r"5 of 10 concurrent requests failed: ConnectionResetError"):
            fire_concurrently(port, "/health", 10)


# --- header handling ----------------------------------------------------------------


class _RateLimitedUpstreamHandler(BaseHTTPRequestHandler):
    """An upstream that sends its own rate-limit headers, in assorted cases."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - stdlib name
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("x-ratelimit-limit", "5000")
        self.send_header("X-RATELIMIT-REMAINING", "4999")
        self.send_header("X-RateLimit-Reset", "1700000000")
        self.send_header("X-Upstream-Other", "kept")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        pass


@pytest.fixture
def rate_limited_upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RateLimitedUpstreamHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_upstream_rate_limit_headers_are_replaced_not_duplicated(rate_limited_upstream):
    config = {
        "routes": [
            {
                "path": "/x",
                "methods": ["GET"],
                "upstream": {"url": rate_limited_upstream},
                "rate_limit": {"requests": 3, "window": "1h", "strategy": "fixed_window", "per": "ip"},
            }
        ]
    }
    with running_gateway(config) as port:
        res = send(port, "GET", "/x")
    assert res.status == 200
    names = [k.lower() for k in res.headers.keys()]
    assert names.count("x-ratelimit-limit") == 1
    assert names.count("x-ratelimit-remaining") == 1
    assert res.headers["X-RateLimit-Limit"] == "3"
    assert res.headers["X-RateLimit-Remaining"] == "2"
    # The upstream's reset time belongs to its limit, not ours, so it is dropped too.
    assert "x-ratelimit-reset" not in names
    assert res.headers["X-Upstream-Other"] == "kept"


# --- configuration inheritance ------------------------------------------------------


def test_inherited_global_limit_follows_the_per_global_auth_ordering(upstream):
    # A route with auth and no rate_limit inherits global_rate_limit. When that
    # default is per: global, auth must still run first, so bad keys can't drain it.
    config = {
        "gateway": {"global_rate_limit": {"requests": 2, "window": "1h", "strategy": "fixed_window", "per": "global"}},
        "routes": [
            {
                "path": "/secure",
                "methods": ["GET"],
                "upstream": {"url": upstream.url},
                "auth": {"type": "api_key", "header": "X-API-Key", "keys": ["good"]},
            },
            {"path": "/open", "methods": ["GET"], "upstream": {"url": upstream.url}},
        ],
    }
    with running_gateway(config) as port:
        bad = [send(port, "GET", "/secure", headers={"X-API-Key": "bad"}).status for _ in range(5)]
        good = [send(port, "GET", "/secure", headers={"X-API-Key": "good"}).status for _ in range(3)]
        # /open has its own instance of the global default, unaffected by /secure.
        open_ = [send(port, "GET", "/open").status for _ in range(3)]
    assert bad == [401] * 5
    assert good == [200, 200, 429]
    assert open_ == [200, 200, 429]
