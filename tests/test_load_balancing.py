"""Load balancing: selection order, distribution, concurrency, route isolation, and
real forwarding to multiple mock upstreams (including the supplied 3:1 route)."""

import threading
import time
from collections import Counter
from pathlib import Path

import pytest

from gatewaykit.balancer import RoundRobin, SingleTarget, SmoothWeightedRoundRobin, make_balancer
from gatewaykit.config import Target, UpstreamConfig, load_config
from mock_upstream import start_mock_upstream
from tests.conftest import running_gateway, send

SUPPLIED_CONFIG = Path(__file__).resolve().parent.parent / "gateway.yaml"


def target(name: str, weight: int = 1) -> Target:
    return Target(url=f"http://{name}:80", scheme="http", host=name, port=80, base_path="", weight=weight)


def picks(balancer, n: int) -> list[str]:
    return [balancer.choose().host for _ in range(n)]


def run_concurrently(fn, n: int, timeout: float = 60) -> list:
    """Call fn(i) for i in range(n) on n threads released together by a barrier.

    Returns every result in index order. Any worker exception is re-raised here,
    and a worker that never finishes fails the test, so a crashed request can't
    silently go missing from the results.
    """
    barrier = threading.Barrier(n)
    missing = object()
    results = [missing] * n
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def worker(i):
        try:
            barrier.wait(timeout=timeout)
            results[i] = fn(i)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the main thread
            with errors_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout)
    assert not any(t.is_alive() for t in threads), "a worker did not finish"
    if errors:
        raise errors[0]
    assert missing not in results, "a worker finished without a result"
    return results


# --- selection order and distribution (unit) ------------------------------------------


def test_single_target_always_chosen():
    balancer = SingleTarget(target("a"))
    assert picks(balancer, 5) == ["a"] * 5


def test_round_robin_cycles_in_config_order():
    balancer = RoundRobin([target("a"), target("b"), target("c")])
    assert picks(balancer, 7) == ["a", "b", "c", "a", "b", "c", "a"]


def test_round_robin_equal_distribution():
    balancer = RoundRobin([target("a"), target("b"), target("c")])
    assert Counter(picks(balancer, 300)) == {"a": 100, "b": 100, "c": 100}


def test_round_robin_ignores_weights():
    balancer = RoundRobin([target("a", 3), target("b", 1)])
    assert picks(balancer, 4) == ["a", "b", "a", "b"]


def test_smooth_weighted_3_to_1_sequence_is_interleaved():
    balancer = SmoothWeightedRoundRobin([target("a", 3), target("b", 1)])
    assert picks(balancer, 8) == ["a", "a", "b", "a"] * 2  # never A A A B


def test_smooth_weighted_classic_5_1_1_sequence():
    # The reference sequence from nginx's implementation.
    balancer = SmoothWeightedRoundRobin([target("a", 5), target("b", 1), target("c", 1)])
    assert picks(balancer, 7) == ["a", "a", "b", "a", "c", "a", "a"]


@pytest.mark.parametrize("weights", [(3, 1), (5, 1, 1), (2, 3, 5), (1, 1), (7,) * 3])
def test_smooth_weighted_exact_share_per_cycle(weights):
    names = [f"t{i}" for i in range(len(weights))]
    balancer = SmoothWeightedRoundRobin([target(n, w) for n, w in zip(names, weights)])
    cycles = 10
    counts = Counter(picks(balancer, sum(weights) * cycles))
    assert counts == {n: w * cycles for n, w in zip(names, weights)}


def test_equal_weights_behave_like_round_robin():
    balancer = SmoothWeightedRoundRobin([target("a", 2), target("b", 2), target("c", 2)])
    assert picks(balancer, 6) == ["a", "b", "c"] * 2


@pytest.mark.parametrize(
    "targets, balance, expected",
    [
        ([target("a")], "weighted_round_robin", SingleTarget),
        ([target("a"), target("b")], "round_robin", RoundRobin),
        ([target("a", 3), target("b")], "weighted_round_robin", SmoothWeightedRoundRobin),
    ],
)
def test_make_balancer_selects_strategy(targets, balance, expected):
    upstream = UpstreamConfig(targets=tuple(targets), balance=balance, timeout=None)
    assert isinstance(make_balancer(upstream), expected)


# --- lock discipline (deterministic) --------------------------------------------------
#
# These check the actual rule directly: every read and write of a balancer's
# mutable state happens while its lock is held. They don't depend on thread
# timing, unlike the concurrent distribution tests below.


class GuardedList(list):
    """A list that fails the test if it is read or written without `lock` held."""

    def __init__(self, items, lock):
        super().__init__(items)
        self._lock = lock

    def __getitem__(self, index):
        assert self._lock.locked(), "balancer state read without holding the lock"
        return super().__getitem__(index)

    def __setitem__(self, index, value):
        assert self._lock.locked(), "balancer state written without holding the lock"
        super().__setitem__(index, value)


class CheckedRoundRobin(RoundRobin):
    """RoundRobin whose rotation index asserts the lock is held on every access."""

    @property
    def _next(self):
        assert self._lock.locked(), "rotation index read without holding the lock"
        return self.__dict__["_next_value"]

    @_next.setter
    def _next(self, value):
        if "_lock" in self.__dict__:  # __init__ assigns the index before creating the lock
            assert self._lock.locked(), "rotation index written without holding the lock"
        self.__dict__["_next_value"] = value


def test_round_robin_reads_and_writes_rotation_only_under_lock():
    balancer = CheckedRoundRobin([target("a"), target("b"), target("c")])
    assert picks(balancer, 6) == ["a", "b", "c"] * 2  # every access passed the lock check
    assert not balancer._lock.locked()  # and the lock is released before choose() returns


def test_smooth_weighted_reads_and_writes_scores_only_under_lock():
    balancer = SmoothWeightedRoundRobin([target("a", 3), target("b", 1)])
    balancer._scores = GuardedList(balancer._scores, balancer._lock)
    assert picks(balancer, 8) == ["a", "a", "b", "a"] * 2
    assert not balancer._lock.locked()


# Sanity checks on the guards themselves: touching state outside the lock must
# fail, otherwise the two tests above would pass vacuously.


def test_round_robin_guard_detects_unlocked_access():
    balancer = CheckedRoundRobin([target("a"), target("b")])
    with pytest.raises(AssertionError, match="without holding the lock"):
        balancer._next


def test_smooth_weighted_guard_detects_unlocked_access():
    balancer = SmoothWeightedRoundRobin([target("a"), target("b")])
    balancer._scores = GuardedList(balancer._scores, balancer._lock)
    with pytest.raises(AssertionError, match="without holding the lock"):
        balancer._scores[0]


# --- concurrent selection (unit) ------------------------------------------------------
#
# Stress tests: 50 threads hammering one balancer. Exact totals are what correct
# locking predicts, but passing runs are evidence, not proof, of race freedom. A
# race can stay hidden by thread scheduling (and by the GIL). The deterministic
# lock-discipline tests above are the real guard.


@pytest.mark.parametrize(
    "balancer, expected",
    [
        (lambda: RoundRobin([target("a"), target("b"), target("c")]), {"a": 1000, "b": 1000, "c": 1000}),
        (lambda: SmoothWeightedRoundRobin([target("a", 3), target("b", 1)]), {"a": 2250, "b": 750}),
    ],
    ids=["round_robin", "weighted_3_1"],
)
def test_concurrent_selection_keeps_exact_totals(balancer, expected):
    # 50 threads x 60 picks = 3000 picks, a whole number of cycles for both cases.
    # A lost or duplicated state update would usually skew the exact counts.
    shared = balancer()
    per_thread = run_concurrently(lambda i: Counter(shared.choose().host for _ in range(60)), 50)
    assert sum(per_thread, Counter()) == expected


# --- real forwarding (integration) ------------------------------------------------------


@pytest.fixture
def mocks():
    servers = [start_mock_upstream(name=name) for name in ("lb-a", "lb-b", "lb-c")]
    yield servers
    for s in servers:
        s.stop()


def route(path, targets, balance):
    return {
        "path": path,
        "methods": ["GET"],
        "strip_prefix": True,
        "upstream": {"targets": targets, "balance": balance},
    }


def test_round_robin_forwards_to_every_upstream(mocks):
    targets = [{"url": m.url} for m in mocks]
    with running_gateway({"routes": [route("/rr", targets, "round_robin")]}) as port:
        served = [send(port, "GET", f"/rr/item/{i}").headers["X-Upstream"] for i in range(9)]
        echo = send(port, "GET", "/rr/item/x").json()
    assert served == ["lb-a", "lb-b", "lb-c"] * 3
    assert [m.request_count for m in mocks] == [4, 3, 3]
    assert echo["path"] == "/item/x"  # strip_prefix still applies per target


def test_weighted_forwarding_matches_weights(mocks):
    a, b, _ = mocks
    targets = [{"url": a.url, "weight": 3}, {"url": b.url, "weight": 1}]
    with running_gateway({"routes": [route("/w", targets, "weighted_round_robin")]}) as port:
        served = [send(port, "GET", "/w").headers["X-Upstream"] for _ in range(40)]
    assert served[:4] == ["lb-a", "lb-a", "lb-b", "lb-a"]
    assert Counter(served) == {"lb-a": 30, "lb-b": 10}
    assert (a.request_count, b.request_count) == (30, 10)


def test_concurrent_requests_split_exactly_by_weight(mocks):
    a, b, _ = mocks
    targets = [{"url": a.url, "weight": 3}, {"url": b.url, "weight": 1}]
    with running_gateway({"routes": [route("/w", targets, "weighted_round_robin")]}) as port:
        responses = run_concurrently(lambda i: send(port, "GET", "/w", timeout=30), 40)
    assert len(responses) == 40
    assert [r.status for r in responses] == [200] * 40
    served = Counter(r.headers["X-Upstream"] for r in responses)
    assert served == {"lb-a": 30, "lb-b": 10}  # what clients saw...
    assert (a.request_count, b.request_count) == (30, 10)  # ...matches what upstreams received


def test_routes_balance_independently(mocks):
    a, b, _ = mocks
    targets = [{"url": a.url}, {"url": b.url}]
    config = {"routes": [route("/one", targets, "round_robin"), route("/two", targets, "round_robin")]}
    with running_gateway(config) as port:
        order = [(path, send(port, "GET", path).headers["X-Upstream"]) for path in ["/one", "/two"] * 3]
    # Requests alternate /one, /two, /one, ... With a single shared rotation the
    # picks would run a, b, a, b, a, b in arrival order, so /one would always get
    # lb-a and /two always lb-b. With per-route rotation each route alternates.
    assert [u for p, u in order if p == "/one"] == ["lb-a", "lb-b", "lb-a"]
    assert [u for p, u in order if p == "/two"] == ["lb-a", "lb-b", "lb-a"]


def test_selection_lock_is_not_held_during_upstream_calls(mocks):
    # Four 1s requests across two targets must overlap. If the balancer lock were
    # held across the upstream call they would serialize (~4s).
    a, b, _ = mocks
    targets = [{"url": a.url}, {"url": b.url}]
    with running_gateway({"routes": [route("/rr", targets, "round_robin")]}) as port:
        started = time.monotonic()
        responses = run_concurrently(lambda i: send(port, "GET", "/rr/slow?delay=1", timeout=30), 4)
        elapsed = time.monotonic() - started
    assert [r.status for r in responses] == [200] * 4
    assert elapsed < 2.5
    assert (a.request_count, b.request_count) == (2, 2)


def test_failed_target_is_not_skipped(mocks, dead_upstream_url):
    # Documented limitation: no health checks or retry yet, so a dead target still
    # gets its turn (502) and the other target is unaffected.
    a = mocks[0]
    targets = [{"url": a.url}, {"url": dead_upstream_url}]
    with running_gateway({"routes": [route("/rr", targets, "round_robin")]}) as port:
        statuses = [send(port, "GET", "/rr").status for _ in range(4)]
    assert statuses == [200, 502, 200, 502]


# --- rejected requests never take a turn ------------------------------------------------
#
# The balancer sits in the proxy, at the end of the pipeline, so a request that auth
# or the rate limiter rejects never reaches choose(). Each test uses an odd number of
# rejections: had they advanced a two-target rotation, the next accepted request
# would land on the other target.


def test_rejected_auth_requests_do_not_advance_rotation(mocks):
    a, b, _ = mocks
    secured = {
        **route("/secure", [{"url": a.url}, {"url": b.url}], "round_robin"),
        "auth": {"type": "api_key", "header": "X-API-Key", "keys": ["good"]},
    }
    good = {"X-API-Key": "good"}
    with running_gateway({"routes": [secured]}) as port:
        served = [send(port, "GET", "/secure", headers=good).headers["X-Upstream"]]
        rejected = [send(port, "GET", "/secure", headers={"X-API-Key": f"bad{i}"}).status for i in range(3)]
        served.append(send(port, "GET", "/secure", headers=good).headers["X-Upstream"])
        rejected.append(send(port, "GET", "/secure").status)  # no key at all
        served.append(send(port, "GET", "/secure", headers=good).headers["X-Upstream"])
    assert rejected == [401] * 4
    assert served == ["lb-a", "lb-b", "lb-a"]  # rotation advanced only for accepted requests
    assert (a.request_count, b.request_count) == (2, 1)


def test_rate_limited_requests_do_not_advance_rotation(mocks):
    a, b, _ = mocks
    limited = {
        **route("/limited", [{"url": a.url}, {"url": b.url}], "round_robin"),
        "rate_limit": {"requests": 2, "window": "1s", "strategy": "sliding_window", "per": "ip"},
    }
    with running_gateway({"routes": [limited]}) as port:
        first = [send(port, "GET", "/limited") for _ in range(2)]
        throttled = [send(port, "GET", "/limited").status for _ in range(3)]
        time.sleep(1.1)  # the first accepted request leaves the 1s sliding window
        after = send(port, "GET", "/limited")
    assert [r.status for r in first] == [200, 200]
    assert throttled == [429] * 3
    assert [r.headers["X-Upstream"] for r in first] == ["lb-a", "lb-b"]
    assert (after.status, after.headers["X-Upstream"]) == (200, "lb-a")  # not lb-b
    assert (a.request_count, b.request_count) == (2, 1)


# --- configuration warnings --------------------------------------------------------------


@pytest.mark.parametrize(
    "balance, weights, warns",
    [
        ("round_robin", [3, 1], True),
        ("round_robin", [1, 1], False),
        ("weighted_round_robin", [3, 1], False),
    ],
)
def test_round_robin_with_weights_warns_at_startup(caplog, balance, weights, warns):
    from gatewaykit.config import parse_config
    from gatewaykit.gateway import Gateway

    targets = [{"url": f"http://127.0.0.1:{9000 + i}", "weight": w} for i, w in enumerate(weights)]
    config = parse_config({"routes": [route("/svc", targets, balance)]})
    with caplog.at_level("WARNING", logger="gatewaykit.gateway"):
        Gateway(config)
    warned = "are ignored" in caplog.text
    assert warned is warns
    if warns:
        assert "route /svc" in caplog.text
        assert f"weights {weights} are ignored" in caplog.text
        assert "use weighted_round_robin" in caplog.text


# --- supplied config: /api/products is weighted 3:1 across 3003 and 3004 ---------------


def test_supplied_products_route_splits_3_to_1():
    config = load_config(SUPPLIED_CONFIG)
    products = next(r for r in config.routes if r.upstream.balance == "weighted_round_robin")
    weights = {t.port: t.weight for t in products.upstream.targets}
    assert weights == {3003: 3, 3004: 1}

    servers = []
    try:
        for port in weights:
            try:
                servers.append(start_mock_upstream(port, host="::"))
            except OSError as exc:
                pytest.skip(f"port {port} from gateway.yaml is unavailable: {exc}")
        with running_gateway(config) as port:
            # 80 requests stays under the supplied global default (100 per IP per minute).
            served = [send(port, "GET", f"{products.path}/{i}").json() for i in range(80)]
    finally:
        for s in servers:
            s.stop()

    upstreams = [e["upstream"] for e in served]
    assert upstreams[:4] == ["upstream-3003", "upstream-3003", "upstream-3004", "upstream-3003"]
    assert Counter(upstreams) == {"upstream-3003": 60, "upstream-3004": 20}
    assert {e["path"] for e in served[:3]} == {"/0", "/1", "/2"}  # strip_prefix on every target
