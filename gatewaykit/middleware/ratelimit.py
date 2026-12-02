"""Rate limiting: fixed-window and sliding-window limiters plus the pipeline middleware.

Concurrency model
-----------------
Each route has its own limiter, and each limiter has one lock. ``hit()`` does
check-and-update atomically under that lock: it decides and records the request
in one critical section, so 50 simultaneous requests against a limit of 10 admit
exactly 10. The lock covers only in-memory dict/deque operations (microseconds);
it is released before the middleware calls the rest of the pipeline, so no lock
is ever held during an upstream network call.

Memory
------
Buckets are created per key (client IP, or one shared key for ``per: global``).
Expired buckets are swept at most once per window, inside ``hit()``, so idle
clients do not accumulate forever. The sweep is O(buckets) but amortised over a
full window of traffic.
"""

from __future__ import annotations

import collections
import math
import threading
import time
from dataclasses import dataclass
from typing import Callable

from ..config import RateLimitConfig
from ..pipeline import Handler, Request, Response

Clock = Callable[[], float]
GLOBAL_KEY = "*"
_RATE_LIMIT_HEADER_PREFIX = "x-ratelimit-"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    retry_after: float  # seconds until a request would be admitted; 0 when allowed


class FixedWindowLimiter:
    """At most ``limit`` requests per key in each aligned window [k*W, (k+1)*W).

    Cheap (one counter per key) but allows up to 2x ``limit`` across a window
    boundary: a burst at the end of one window plus one at the start of the next.
    """

    def __init__(self, limit: int, window: float, clock: Clock = time.monotonic):
        self.limit = limit
        self.window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, list] = {}  # key -> [window_index, count]
        self._last_sweep = clock()

    def hit(self, key: str) -> Decision:
        with self._lock:
            # Read the clock under the lock so time is non-decreasing across
            # critical sections. Read outside, a thread holding a stale "now"
            # could enter after a newer one and reset the current window.
            now = self._clock()
            index = math.floor(now / self.window)
            self._maybe_sweep(now, index)
            bucket = self._buckets.get(key)
            if bucket is None or bucket[0] != index:
                bucket = self._buckets[key] = [index, 0]
            if bucket[1] < self.limit:
                bucket[1] += 1
                return Decision(True, self.limit, self.limit - bucket[1], 0.0)
        return Decision(False, self.limit, 0, (index + 1) * self.window - now)

    def _maybe_sweep(self, now: float, index: int) -> None:
        if now - self._last_sweep < self.window:
            return
        self._last_sweep = now
        for key in [k for k, (i, _) in self._buckets.items() if i < index]:
            del self._buckets[key]

    def __len__(self) -> int:
        with self._lock:
            return len(self._buckets)


class SlidingWindowLimiter:
    """At most ``limit`` requests per key in any rolling ``window`` (exact log).

    Keeps the timestamps of admitted requests; a request admitted at t stops
    counting at exactly t + window. Memory is O(limit) per active key, which is
    fine for the limits a gateway config sets (tens to hundreds).
    """

    def __init__(self, limit: int, window: float, clock: Clock = time.monotonic):
        self.limit = limit
        self.window = window
        self._clock = clock
        self._lock = threading.Lock()
        self._logs: dict[str, collections.deque] = {}
        self._last_sweep = clock()

    def hit(self, key: str) -> Decision:
        with self._lock:
            # Clock read under the lock keeps each log sorted (append-only in
            # time order), which the popleft() pruning below relies on.
            now = self._clock()
            horizon = now - self.window
            self._maybe_sweep(now, horizon)
            log = self._logs.get(key)
            if log is None:
                log = self._logs[key] = collections.deque()
            while log and log[0] <= horizon:
                log.popleft()
            if len(log) < self.limit:
                log.append(now)
                return Decision(True, self.limit, self.limit - len(log), 0.0)
            retry_after = log[0] + self.window - now
        return Decision(False, self.limit, 0, retry_after)

    def _maybe_sweep(self, now: float, horizon: float) -> None:
        if now - self._last_sweep < self.window:
            return
        self._last_sweep = now
        # The newest entry is last; if even that has expired, the key is idle.
        for key in [k for k, log in self._logs.items() if not log or log[-1] <= horizon]:
            del self._logs[key]

    def __len__(self) -> int:
        with self._lock:
            return len(self._logs)


_STRATEGIES = {"fixed_window": FixedWindowLimiter, "sliding_window": SlidingWindowLimiter}


def make_limiter(config: RateLimitConfig, clock: Clock = time.monotonic):
    return _STRATEGIES[config.strategy](config.requests, config.window, clock)


class RateLimit:
    """Middleware: 429 with Retry-After when over the limit; otherwise pass through."""

    def __init__(self, config: RateLimitConfig, clock: Clock = time.monotonic):
        self.config = config
        self.limiter = make_limiter(config, clock)

    def __call__(self, request: Request, next_handler: Handler) -> Response:
        key = request.client_ip if self.config.per == "ip" else GLOBAL_KEY
        decision = self.limiter.hit(key)  # lock is taken and released inside hit()
        limit_headers = [("X-RateLimit-Limit", str(decision.limit)), ("X-RateLimit-Remaining", str(decision.remaining))]

        if not decision.allowed:
            retry_after = max(1, math.ceil(decision.retry_after))
            return Response.json(
                429,
                {"error": "rate_limited", "message": "too many requests", "retry_after": retry_after},
                headers=[("Retry-After", str(retry_after)), *limit_headers],
            )

        response = next_handler(request)
        # The gateway's limit is the one the client is subject to. Drop the whole
        # X-RateLimit-* family an upstream may have sent (any case, including ones
        # we don't set, such as X-RateLimit-Reset) so the client never sees two
        # conflicting values or a mix of the upstream's limit and ours.
        response.headers = [(k, v) for k, v in response.headers if not k.lower().startswith(_RATE_LIMIT_HEADER_PREFIX)]
        response.headers.extend(limit_headers)
        return response
