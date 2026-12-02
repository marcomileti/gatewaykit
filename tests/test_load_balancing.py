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


# --- concurrent selection (unit) ------------------------------------------------------


@pytest.mark.parametrize(
    "balancer, expected",
    [
        (lambda: RoundRobin([target("a"), target("b"), target("c")]), {"a": 1000, "b": 1000, "c": 1000}),
        (lambda: SmoothWeightedRoundRobin([target("a", 3), target("b", 1)]), {"a": 2250, "b": 750}),
    ],
    ids=["round_robin", "weighted_3_1"],
)
def test_concurrent_selection_loses_no_updates(balancer, expected):
    # 50 threads x 60 picks = 3000 picks, a whole number of cycles for both cases.
    # Any lost or duplicated state update would skew the exact counts.
    shared = balancer()
    barrier = threading.Barrier(50)
    counts: Counter = Counter()
    counts_lock = threading.Lock()

    def worker():
        barrier.wait()
        local = Counter(shared.choose().host for _ in range(60))
        with counts_lock:
            counts.update(local)

    threads = [threading.Thread(target=worker) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert counts == expected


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
        barrier = threading.Barrier(40)
        statuses, lock = [], threading.Lock()

        def worker():
            barrier.wait()
            status = send(port, "GET", "/w", timeout=30).status
            with lock:
                statuses.append(status)

        threads = [threading.Thread(target=worker) for _ in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert statuses.count(200) == 40
    assert (a.request_count, b.request_count) == (30, 10)


def test_routes_balance_independently(mocks):
    a, b, _ = mocks
    targets = [{"url": a.url}, {"url": b.url}]
    config = {"routes": [route("/one", targets, "round_robin"), route("/two", targets, "round_robin")]}
    with running_gateway(config) as port:
        order = [(path, send(port, "GET", path).headers["X-Upstream"]) for path in ["/one", "/two"] * 3]
    # With shared state, /one would see lb-a, lb-a, lb-b... instead of alternating.
    assert [u for p, u in order if p == "/one"] == ["lb-a", "lb-b", "lb-a"]
    assert [u for p, u in order if p == "/two"] == ["lb-a", "lb-b", "lb-a"]


def test_selection_lock_is_not_held_during_upstream_calls(mocks):
    # Four 1s requests across two targets must overlap. If the balancer lock were
    # held across the upstream call they would serialize (~4s).
    a, b, _ = mocks
    targets = [{"url": a.url}, {"url": b.url}]
    with running_gateway({"routes": [route("/rr", targets, "round_robin")]}) as port:
        threads = [threading.Thread(target=send, args=(port, "GET", "/rr/slow?delay=1")) for _ in range(4)]
        started = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.monotonic() - started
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
