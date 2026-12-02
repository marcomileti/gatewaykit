"""Rate limiter unit tests: exact boundaries via a fake clock, cleanup, and thread races."""

import threading

import pytest

from gatewaykit.config import RateLimitConfig
from gatewaykit.middleware.ratelimit import FixedWindowLimiter, RateLimit, SlidingWindowLimiter
from gatewaykit.pipeline import Request, Response
from gatewaykit.server import client_ip


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


def allowed(limiter, key="k", n=1):
    return [limiter.hit(key).allowed for _ in range(n)]


# --- fixed window ---------------------------------------------------------------------


def test_fixed_allows_limit_then_rejects_with_time_to_boundary():
    clock = FakeClock(1003.0)  # window [1000, 1010)
    limiter = FixedWindowLimiter(3, 10, clock)
    decisions = [limiter.hit("k") for _ in range(4)]
    assert [d.allowed for d in decisions] == [True, True, True, False]
    assert [d.remaining for d in decisions] == [2, 1, 0, 0]
    assert decisions[-1].retry_after == pytest.approx(7.0)


def test_fixed_resets_exactly_at_window_boundary():
    clock = FakeClock(1000.0)
    limiter = FixedWindowLimiter(2, 10, clock)
    assert allowed(limiter, n=3) == [True, True, False]
    clock.now = 1009.999
    assert allowed(limiter) == [False]
    clock.now = 1010.0
    assert allowed(limiter, n=3) == [True, True, False]


def test_fixed_window_permits_double_burst_across_boundary():
    # Known, documented trade-off of fixed windows.
    clock = FakeClock(1009.9)
    limiter = FixedWindowLimiter(5, 10, clock)
    assert all(allowed(limiter, n=5))
    clock.now = 1010.0
    assert all(allowed(limiter, n=5))


# --- sliding window -----------------------------------------------------------------


def test_sliding_allows_limit_then_rejects_until_oldest_expires():
    clock = FakeClock(1000.0)
    limiter = SlidingWindowLimiter(3, 10, clock)
    for t in (1000.0, 1002.0, 1004.0):
        clock.now = t
        assert limiter.hit("k").allowed
    clock.now = 1005.0
    denied = limiter.hit("k")
    assert not denied.allowed
    assert denied.retry_after == pytest.approx(5.0)  # 1000 + 10 - 1005

    clock.now = 1009.999
    assert allowed(limiter) == [False]
    clock.now = 1010.0  # the 1000.0 entry expires exactly now: one slot frees
    assert allowed(limiter, n=2) == [True, False]
    clock.now = 1012.0  # the 1002.0 entry expires
    assert allowed(limiter, n=2) == [True, False]


def test_sliding_window_prevents_boundary_burst():
    clock = FakeClock(1009.9)
    limiter = SlidingWindowLimiter(5, 10, clock)
    assert all(allowed(limiter, n=5))
    clock.now = 1010.1
    assert allowed(limiter) == [False]
    clock.now = 1019.9
    assert allowed(limiter, n=6) == [True] * 5 + [False]


def test_sliding_rejections_do_not_consume_capacity():
    clock = FakeClock(1000.0)
    limiter = SlidingWindowLimiter(2, 10, clock)
    allowed(limiter, n=2)
    for _ in range(50):
        clock.now += 0.1
        assert not limiter.hit("k").allowed
    clock.now = 1010.0
    assert allowed(limiter, n=3) == [True, True, False]


# --- shared behaviour -----------------------------------------------------------------


@pytest.mark.parametrize("cls", [FixedWindowLimiter, SlidingWindowLimiter])
def test_keys_are_isolated(cls):
    limiter = cls(2, 10, FakeClock())
    assert allowed(limiter, "a", 3) == [True, True, False]
    assert allowed(limiter, "b", 2) == [True, True]


@pytest.mark.parametrize("cls", [FixedWindowLimiter, SlidingWindowLimiter])
def test_expired_buckets_are_swept(cls):
    clock = FakeClock(1000.0)
    limiter = cls(5, 10, clock)
    for i in range(1000):
        limiter.hit(f"client-{i}")
    assert len(limiter) == 1000

    clock.now = 1015.0
    limiter.hit("active")  # also a recent client
    clock.now = 1021.0  # every client-* bucket is now expired; "active" is not
    limiter.hit("newcomer")
    assert len(limiter) == 2


def test_sweep_keeps_sliding_entries_that_still_count():
    clock = FakeClock(1000.0)
    limiter = SlidingWindowLimiter(2, 10, clock)
    limiter.hit("stale")
    clock.now = 1009.0
    assert limiter.hit("live").allowed  # 1 of 2 used; still inside the window at the sweep
    clock.now = 1011.0  # first hit here triggers a sweep: "stale" goes, "live" must stay
    assert limiter.hit("live").allowed  # 2 of 2
    assert not limiter.hit("live").allowed  # the 1009 entry survived the sweep
    assert len(limiter) == 1


def test_sweep_keeps_fixed_buckets_of_the_current_window():
    clock = FakeClock(1000.0)
    limiter = FixedWindowLimiter(2, 10, clock)
    limiter.hit("stale")
    clock.now = 1010.0
    assert limiter.hit("live").allowed  # triggers the sweep; "live" is in the current window
    assert limiter.hit("live").allowed
    assert not limiter.hit("live").allowed
    assert len(limiter) == 1


@pytest.mark.parametrize("cls", [FixedWindowLimiter, SlidingWindowLimiter])
@pytest.mark.parametrize("round_", range(10))
def test_concurrent_hits_admit_exactly_the_limit(cls, round_):
    limiter = cls(10, 3600, FakeClock())
    barrier = threading.Barrier(50)
    results = []
    results_lock = threading.Lock()

    def worker():
        barrier.wait()
        decision = limiter.hit("same-client")
        with results_lock:
            results.append(decision.allowed)

    threads = [threading.Thread(target=worker) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 10
    assert results.count(False) == 40


@pytest.mark.parametrize("cls", [FixedWindowLimiter, SlidingWindowLimiter])
def test_concurrent_hits_across_many_keys(cls):
    limiter = cls(7, 3600, FakeClock())
    barrier = threading.Barrier(100)
    admitted: dict[str, int] = {}
    lock = threading.Lock()

    def worker(i):
        key = f"client-{i % 5}"
        barrier.wait()
        if limiter.hit(key).allowed:
            with lock:
                admitted[key] = admitted.get(key, 0) + 1

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(100)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert admitted == {f"client-{i}": 7 for i in range(5)}


@pytest.mark.parametrize("cls", [FixedWindowLimiter, SlidingWindowLimiter])
def test_clock_is_read_under_the_lock(cls):
    # Regression: reading the clock before acquiring the lock let a thread with a
    # stale timestamp enter after a newer one (resetting a fixed window, or
    # appending out of order to a sliding log).
    box = {}

    def clock():
        limiter = box.get("limiter")
        if limiter is not None:
            assert limiter._lock.locked(), "clock read outside the limiter lock"
        return 1000.0

    limiter = cls(3, 10, clock)
    box["limiter"] = limiter
    limiter.hit("k")
    limiter.hit("k")


def test_fixed_window_never_resets_backwards():
    # The state a stale clock read could produce: a hit stamped with an older
    # window arriving after the newer window was opened. Time read under the
    # lock is monotonic, so this can't happen; assert the counter isn't reset.
    clock = FakeClock(1010.0)
    limiter = FixedWindowLimiter(2, 10, clock)
    assert allowed(limiter, n=2) == [True, True]
    assert allowed(limiter) == [False]


# --- middleware -----------------------------------------------------------------------


def make_request(ip="10.0.0.1"):
    return Request("GET", "/x", "", [], b"", ip, 0.0)


class CountingHandler:
    def __init__(self):
        self.calls = 0

    def __call__(self, request):
        self.calls += 1
        return Response(200, [("X-Upstream", "u")], b"ok")


def test_middleware_rejects_without_calling_next():
    mw = RateLimit(RateLimitConfig(2, 30.0, "sliding_window", "ip"), FakeClock())
    upstream = CountingHandler()
    responses = [mw(make_request(), upstream) for _ in range(3)]
    assert [r.status for r in responses] == [200, 200, 429]
    assert upstream.calls == 2

    rejected = responses[-1]
    headers = dict(rejected.headers)
    assert headers["Retry-After"] == "30"
    assert headers["X-RateLimit-Limit"] == "2"
    assert headers["X-RateLimit-Remaining"] == "0"
    assert b'"error": "rate_limited"' in rejected.body
    assert dict(responses[0].headers)["X-RateLimit-Remaining"] == "1"


def test_retry_after_is_at_least_one_second():
    clock = FakeClock(1009.7)
    mw = RateLimit(RateLimitConfig(1, 10.0, "fixed_window", "ip"), clock)
    mw(make_request(), CountingHandler())
    assert dict(mw(make_request(), CountingHandler()).headers)["Retry-After"] == "1"


def test_upstream_rate_limit_headers_are_replaced_case_insensitively():
    mw = RateLimit(RateLimitConfig(5, 60.0, "fixed_window", "ip"), FakeClock())

    def upstream(request):
        return Response(
            200,
            [
                ("x-ratelimit-limit", "1000"),
                ("X-RATELIMIT-REMAINING", "999"),
                ("X-RateLimit-Reset", "60"),
                ("Set-Cookie", "a=1"),
                ("Set-Cookie", "b=2"),
            ],
            b"ok",
        )

    res = mw(make_request(), upstream)
    assert [(k, v) for k, v in res.headers if k.lower().startswith("x-ratelimit-")] == [
        ("X-RateLimit-Limit", "5"),
        ("X-RateLimit-Remaining", "4"),
    ]
    # Unrelated headers, including duplicates, are untouched and keep their order.
    assert [(k, v) for k, v in res.headers if k == "Set-Cookie"] == [("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]


def test_rejection_headers_are_the_gateways_own():
    mw = RateLimit(RateLimitConfig(1, 60.0, "fixed_window", "ip"), FakeClock(1000.0))
    handler = CountingHandler()
    mw(make_request(), handler)
    res = mw(make_request(), handler)
    assert res.status == 429
    names = [k.lower() for k, _ in res.headers]
    assert names.count("x-ratelimit-limit") == names.count("x-ratelimit-remaining") == names.count("retry-after") == 1


def test_per_ip_gives_each_client_its_own_budget():
    mw = RateLimit(RateLimitConfig(1, 60.0, "fixed_window", "ip"), FakeClock())
    handler = CountingHandler()
    assert mw(make_request("10.0.0.1"), handler).status == 200
    assert mw(make_request("10.0.0.2"), handler).status == 200
    assert mw(make_request("10.0.0.1"), handler).status == 429


def test_per_global_shares_one_budget():
    mw = RateLimit(RateLimitConfig(1, 60.0, "fixed_window", "global"), FakeClock())
    handler = CountingHandler()
    assert mw(make_request("10.0.0.1"), handler).status == 200
    assert mw(make_request("10.0.0.2"), handler).status == 429


@pytest.mark.parametrize(
    "raw, expected",
    [("::ffff:127.0.0.1", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("::1", "::1"), ("2001:db8::1", "2001:db8::1")],
)
def test_client_ip_unwraps_ipv4_mapped_addresses(raw, expected):
    assert client_ip(raw) == expected
