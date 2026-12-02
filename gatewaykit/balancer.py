"""Upstream target selection for routes with one or more targets.

Each route's proxy owns one balancer, so balancing state is per route: two
routes that list the same upstream URLs rotate independently.

Thread safety: ``choose()`` mutates shared state (the rotation position or the
weighted counters) under a lock held only for that in-memory update. The proxy
calls ``choose()`` and then does network I/O after the lock is released, so a
slow upstream never blocks selection for other requests.
"""

from __future__ import annotations

import threading
from typing import Protocol, Sequence

from .config import Target, UpstreamConfig


class Balancer(Protocol):
    def choose(self) -> Target: ...


class SingleTarget:
    """One target: no state, no lock."""

    def __init__(self, target: Target):
        self._target = target

    def choose(self) -> Target:
        return self._target


class RoundRobin:
    """Targets in order, one request each. Weights are ignored by design."""

    def __init__(self, targets: Sequence[Target]):
        self._targets = tuple(targets)
        self._next = 0
        self._lock = threading.Lock()

    def choose(self) -> Target:
        with self._lock:
            target = self._targets[self._next]
            self._next = (self._next + 1) % len(self._targets)
        return target


class SmoothWeightedRoundRobin:
    """nginx's smooth weighted round robin.

    Each pick adds every target's weight to its running score, chooses the
    highest score (ties: earliest in config order), and subtracts the total
    weight from the winner. Over any run of ``sum(weights)`` picks each target is
    chosen exactly ``weight`` times, and picks are interleaved rather than
    bursty: weights 3:1 give A A B A, not A A A B; weights 5:1:1 give
    A A B A C A A.
    """

    def __init__(self, targets: Sequence[Target]):
        self._targets = tuple(targets)
        self._weights = tuple(t.weight for t in self._targets)
        self._total = sum(self._weights)
        self._scores = [0] * len(self._targets)
        self._lock = threading.Lock()

    def choose(self) -> Target:
        with self._lock:
            best = 0
            for i, weight in enumerate(self._weights):
                self._scores[i] += weight
                if self._scores[i] > self._scores[best]:
                    best = i
            self._scores[best] -= self._total
        return self._targets[best]


def make_balancer(upstream: UpstreamConfig) -> Balancer:
    if len(upstream.targets) == 1:
        return SingleTarget(upstream.targets[0])
    if upstream.balance == "weighted_round_robin":
        return SmoothWeightedRoundRobin(upstream.targets)
    return RoundRobin(upstream.targets)
