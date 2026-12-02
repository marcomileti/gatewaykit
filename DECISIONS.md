# DECISIONS

A running log of what I built, in what order, and why. Updated at each milestone.

## Prioritisation

Order of work, from most to least important:

1. **Config loading and validation.** Every feature depends on it. The evaluators will also run a different config, so the parser must be generic and its errors must be clear.
2. **The non-negotiable baseline:** listen on the port, `/health`, proxying, 404, 405.
3. **Prefix stripping, timeouts, upstream error mapping.** These are needed for basic correctness: without them, a slow or dead upstream ties up gateway threads or returns confusing errors.
4. **API key auth.** This is a security boundary. Until it's built, a route that configures auth must not be left open (see "Fallback behaviour").
5. **Rate limiting** (fixed and sliding window, global default with per-route overrides). This needs locking that is safe under concurrent requests.
6. **Load balancing.**
7. **Stretch features:** retry, circuit breaker, request/response transforms, active health checks.

## Architecture

```
socket ─► server.py ─► gateway.py ─────────► route pipeline ─────────► proxy.py ─► upstream
          parse and    /health, router       [middleware...]           terminal
          frame HTTP   404/405, 500 guard    built once per route      handler
```

- **`server.py` handles the HTTP wire protocol and nothing else.** It reads request bodies (Content-Length or chunked) with strict validation (see "Request hardening"), enforces the body size limit, and always writes an exact `Content-Length`. It uses `ThreadingHTTPServer` with HTTP/1.1 keep-alive.
- **`gateway.py` dispatches requests and doesn't touch sockets.** `Gateway.handle(Request) -> Response` answers `/health` itself, resolves the route, and runs that route's pre-built handler. Any exception that escapes a pipeline becomes a 500 and is logged.
- **`pipeline.py`:** a middleware is a plain callable `(request, next_handler) -> Response`. `chain()` wraps the middlewares around the proxy. I chose this over a class hierarchy, a plugin registry, or a separate before/after hook system because it's the smallest abstraction that still covers every feature in the schema:
  - **Short-circuit** by returning a response without calling `next_handler`: auth, rate limiting, an open circuit breaker.
  - **Wrap the call**: retry, circuit-breaker bookkeeping.
  - **Change the request or response**: transforms.

  Adding a feature means one callable plus one line in `build_route_handler`.
- **Each route's handler is built once at startup**, so per-request work is only what the request itself needs. Each feature's state (rate-limit buckets, balancer position, breaker state) will belong to the object for that route, not to a global.
- **`router.py`:** the longest matching prefix wins, matching only on whole path segments, so `/api/users` does not match `/api/usersettings`. Order in the config doesn't matter. If the longest matching route doesn't allow the method, the answer is 405, even when a shorter route would allow it: the most specific route owns the path.
- **Header handling:** headers are kept as lists of `(name, value)` pairs, so duplicates such as multiple `Set-Cookie` headers survive. Hop-by-hop headers are removed in both directions, including any named in the `Connection` header.

## Baseline decisions

- **Port:** the gateway listens on `gateway.port` from the config, or 8080 if it's missing. `--port` overrides it (tests use this). The config path comes from the command-line argument or the `GATEWAYKIT_CONFIG` environment variable.
- **`/health` always belongs to the gateway**, even if a configured route such as `/` would match it. `GET` and `HEAD` are allowed; other methods get 405.
- **Error responses are JSON:** `{"error": "<code>", "message": "..."}`. 405 responses include an `Allow` header.
- **Request paths are normalised before routing.** Ambiguous spellings are rejected with 400. See "Request hardening".
- **Forwarded headers:** the gateway sets `Host` to the upstream's address, appends the client IP to `X-Forwarded-For`, and sets `X-Forwarded-Host` and `X-Forwarded-Proto`.
- **Response bodies are fully buffered, not streamed.** This is simpler, it guarantees an exact `Content-Length`, and response transforms will need the whole body anyway. The cost is memory use and latency on very large responses (see "Next steps").
- **One upstream connection per request**, closed in `finally` on every code path. There's no connection pooling yet (see "Next steps").
- **Limits:** request bodies are capped at 10 MiB (larger ones get 413). The listen backlog is raised from Python's default of 5 to 128, so bursts of concurrent requests aren't refused.

## Prefix stripping, timeouts, upstream errors

- **`strip_prefix`:** the route prefix is cut off on a whole-segment boundary, so `/api/products/123` becomes `/123`, and `/api/products` on its own becomes `/`. The query string is always kept. If an upstream URL has its own path (`http://host/v2`), that path is added in front: `/v2/123`.
- **The timeout covers the whole upstream exchange, not each read.** `upstream.timeout` overrides `gateway.global_timeout`. The deadline covers connecting, sending, waiting for headers, and reading the body. Before each socket operation, the socket timeout is set to the time left before the deadline. A plain socket timeout only limits each individual `recv()`, so an upstream sending one byte every few seconds would never trigger it (`test_timeout_is_a_total_deadline_not_per_read` covers this case).
- **Error mapping:**
  - Deadline exceeded → **504** `gateway_timeout`.
  - Connection refused, reset, DNS failure, malformed or cut-off reply, or a body over 50 MiB → **502** `bad_gateway`.
  - The upstream's own 4xx or 5xx responses pass through unchanged, because the client should see the upstream's actual error.
  - Every failure is logged with the upstream, method and path.
- **Connecting also counts against the deadline.** Python's `socket.create_connection` applies its timeout to *each* address a hostname resolves to, one after another. So `localhost` (which resolves to both `::1` and `127.0.0.1`) could take twice the route timeout. The proxy uses its own connect function that gives each address attempt only the time left. DNS lookup itself is still not time-limited, because the standard library offers no timeout for it. That is acceptable for the IP and `localhost` upstreams used here.
- **Listening on IPv6 and IPv4 by default.** The gateway binds `::` with IPv4 also accepted, and falls back to `0.0.0.0` if IPv6 isn't available. With IPv4 only, a client that resolves `localhost` to `::1` first stalled for about 2 s per request on Windows. A live test measured it: every request was about 2 s slow until this changed.
- **A known platform quirk:** on Windows, connecting to a port nobody is listening on takes about 2 s per address, because the OS retries after being refused. A plain `socket.connect()` shows the same delay. So a dead `localhost` upstream returns 502 after about 4 s on Windows, and immediately on Linux. The deadline fix above means this delay can never exceed the route's timeout.
- **No locks are held around network calls.** Nothing in the proxy path uses shared mutable state, so slow upstreams only block their own threads (`test_slow_upstream_does_not_block_other_requests`). The rate limiter and the load balancer follow the same rule (see their sections).

## API key auth

- **A missing key and a wrong key both return 401** `{"error": "unauthorized"}`. I used 401 rather than 403 because the client hasn't authenticated at all. The two cases share a status code so the response doesn't reveal whether a given key exists, though the messages differ to help legitimate callers debug.
- **Keys are compared in constant time.** `hmac.compare_digest` is run against *every* configured key with no early exit, so response timing reveals neither a partial match nor which key matched.
- **The key header is removed before forwarding.** Upstreams never see client credentials, so a leaky upstream log can't expose them.
- **The header name comes from the config and is matched case-insensitively.** Values are case-sensitive and must match exactly; there's no trimming.
- **Routing runs before auth,** so 404 and 405 come back before any key is checked. Those answers depend only on the public route table, so they reveal nothing about keys.
- **No fallback is needed any more.** Config validation only accepts `type: api_key`, so an unknown auth type such as `jwt` fails at startup. A route that asks for authentication can therefore never be served without it.

## Rate limiting

- **Each route has its own limiter.** A route without a `rate_limit` gets its *own* limiter built from `global_rate_limit`; it does not share a bucket with other routes. "Applied to all routes" reads most naturally as "each route gets this limit". A single gateway-wide bucket would let traffic to one route use up the limit for every other route. A route's `rate_limit` replaces the global settings entirely (no field-by-field merging) and can be stricter or looser. With no global default and no override, the route is unlimited.
- **Bucket keys:** `per: ip` uses the client's socket address. `X-Forwarded-For` is ignored because any client can set it to anything. `per: global` uses one shared key for the route. Behind a trusted load balancer you'd configure which proxies to trust and use the real client IP they report. That's left out because the schema has no way to express it.
- **IPv4 clients are normalised.** On the dual-stack socket an IPv4 client appears as `::ffff:1.2.3.4`. The server converts it back to `1.2.3.4`, so per-IP limits and `X-Forwarded-For` see one consistent address. Without this, the same client would get different limits depending on how the gateway was started.
- **Fixed window:** a counter for each key in windows lined up on the clock, `[k·W, (k+1)·W)`. It's cheap, but it allows up to 2× the limit in a short burst that straddles a boundary. A unit test documents this deliberately.
- **Sliding window:** an exact log of the timestamps of accepted requests for each key. A request accepted at `t` stops counting at exactly `t + W`. There is no boundary burst, and rejected requests don't use up capacity. Memory is O(limit) for each active key, which is fine for typical gateway limits (tens to hundreds). For very large limits I'd switch to the sliding-window *counter* approximation (two counters per key).
- **Thread safety:** each limiter has one lock, and `hit()` checks and records the request inside a single locked step. The lock covers only dictionary and deque operations. It is released before the middleware calls the rest of the pipeline, so no lock is ever held during an upstream call. Tests:
  - A barrier releases 50 threads onto a limit of 10, ten rounds per strategy: exactly 10 get through every time.
  - 100 threads across 5 keys: each key gets exactly its limit.
  - 50 concurrent HTTP requests end to end: exactly 10 responses with 200, 40 with 429, and the mock upstream's counter shows exactly 10 requests reached it.
- **One lock per limiter, not finer-grained locking.** The locked section is microseconds of dictionary work, so contention is negligible next to a network round trip. Per-key or striped locks would add complexity for no gain at this scale.
- **Expired-bucket cleanup:** at most once per window, `hit()` removes buckets that no longer count: an old fixed window, or a sliding log whose newest entry has expired. Idle clients therefore can't build up without limit. The cost is O(buckets) once per window. The number of buckets within one window is not capped. Capping it to limit memory when an attacker rotates through many IPs is a "next step".
- **Rejection:** 429 with `{"error": "rate_limited", "retry_after": N}` and a `Retry-After: N` header, where N is the seconds until a request would be accepted, rounded up, minimum 1. Accepted responses carry `X-RateLimit-Limit` and `X-RateLimit-Remaining`.
- **Whether rate limiting runs before or after auth depends on `per`.** 404 and 405 are decided before any route pipeline runs, so they never count either way.
  - **`per: ip` → rate limit first.** Failed key guesses use up the guesser's own bucket, which throttles key guessing. Remaining risk: a legitimate client sharing an IP with a guesser (behind NAT, for example) can be throttled along with it.
  - **`per: global` → auth first.** An independent review pointed out that the original fixed order (rate limit first) let *unauthenticated* callers drain the route's single shared bucket and lock out every legitimate client: a cheap denial of service. Now only authenticated requests use the shared budget (`test_unauthenticated_traffic_cannot_drain_a_global_bucket`). The cost is that key guessing on such routes isn't rate-limited by the gateway. Constant-time comparison and long random keys limit that risk, and an outer per-IP limit is listed in "Next steps".
- **The clock is read inside the lock.** The review also found the first version read the clock *before* taking the lock. A thread holding an older timestamp could then enter after a newer one. In the fixed window, it would see an "old" window number and reset the current window's counter. In the sliding window, it would append out of order, which breaks the oldest-first pruning. Reading the clock under the lock means time only moves forward from one locked section to the next (`test_clock_is_read_under_the_lock`).
- **Tests use a fake clock** to check exact boundaries: the fixed window resets at exactly `k·W`, and a sliding entry expires at exactly `t + W`. Integration tests use 1-hour windows so a burst can never straddle a fixed-window boundary and make the test flaky. The test for the supplied `orders` route (10 s window) waits until the burst can't cross a boundary.

## Load balancing

- **The strategy follows `balance`:** `round_robin` → `RoundRobin`, `weighted_round_robin` → `SmoothWeightedRoundRobin`. A route with one target (`url`, or a one-item `targets` list) uses `SingleTarget`, which has no state and no lock. `balance` defaults to `round_robin` when omitted.
- **`round_robin` ignores weights.** That's the literal meaning of plain round robin, and the config gives each strategy its own name. A config that wants weights asks for `weighted_round_robin`. Weights must be integers ≥ 1; zero is rejected when the config loads.
- **Weighted uses smooth weighted round robin** (nginx's algorithm) rather than repeating each target `weight` times in a row. Each pick adds every target's weight to a running score, picks the highest score (ties go to the earliest target in the config), and subtracts the total weight from the winner. Over any run of `sum(weights)` picks, each target gets exactly `weight` turns, and they're spread out: 3:1 gives `A A B A`, not `A A A B`, so the lighter target never waits a whole block. Tests check nginx's reference sequence for 5:1:1 and exact shares for several weight sets.
- **Each route has its own balancing state.** Each route's `UpstreamProxy` builds its own balancer at startup, so two routes listing the same URLs rotate independently (`test_routes_balance_independently`).
- **Thread safety:** each balancer has one lock, held only while it updates its rotation position or scores. `UpstreamProxy` calls `choose()` and gets the target after the lock is released, so all network I/O runs unlocked. Tests:
  - 50 threads × 60 picks give exact counts (no lost updates).
  - 40 concurrent HTTP requests on a 3:1 route reach the mocks exactly 30/10.
  - Four 1-second upstream calls through one balancer finish in about 1 s, not 4 s, so the lock isn't held during the upstream call.
- **For the supplied config,** `/api/products` sends `A A B A …` across `:3003`/`:3004`. 80 real requests reach them exactly 60/20, and `strip_prefix` applies on both targets. (80, not more, keeps the test under the supplied global default of 100 requests per IP per minute.)
- **Limitation: dead targets are not skipped.** `health_check` and `retry` aren't implemented, so a dead target still gets its turn and returns 502 for that request (`test_failed_target_is_not_skipped`). The other targets are unaffected. Passive failure tracking plus `health_check` would let the balancer skip unhealthy targets. That's the natural next step, and the `Balancer.choose()` interface leaves room for it.

## Request hardening (after independent review)

An independent review found ways to get malformed or ambiguous requests past the parser. Each fix has regression tests in `tests/test_request_hardening.py`.

- **Chunk sizes must be strictly hex digits.** Python's `int(x, 16)` accepts `-5`, `+5`, `0x5` and `5_0`. A negative size made `rfile.read(-5)` read until the connection closed, so one request could pin a server thread. Chunk sizes must now be 1–16 hex digits, optionally followed by `;extensions`. Anything else gets 400.
- **Framing headers must be single and well-formed.** If the gateway and an upstream could disagree on where a body ends, that is a request-smuggling risk. The server now rejects all of these with 400:
  - more than one `Content-Length` header, even with equal values;
  - more than one `Transfer-Encoding` header;
  - both `Transfer-Encoding` and `Content-Length` together;
  - any `Content-Length` that isn't plain digits. Python's `int()` would otherwise accept `+3`, ` 3` and `1_0`.

  Transfer codings other than a single `chunked` get 501.
- **Ambiguous paths can't bypass route auth.** The gateway routes (and so authenticates) on the path it sees, but upstreams decode paths themselves. If the two disagree, a protected route can be reached through a less specific open route. For example, `/api/%69nternal` failed to match `/api/internal` (which requires auth) and fell through to an open `/api` route, whose upstream decoded it back to `/api/internal`. `normalize_path` now runs before routing:
  - It decodes percent-encoded *unreserved* characters (RFC 3986 §6.2.2.2, which says this doesn't change meaning), so `/api/%69nternal` is routed, authenticated and forwarded as `/api/internal`.
  - Other percent-escapes are kept but upper-cased.
  - It rejects with 400: an encoded `/` or `\`, a literal backslash, NUL and control characters, malformed escapes, `.` and `..` segments (encoded or not), and empty segments (`//`).
  - The request target is split by hand. `urlsplit("//api/x")` would treat `api` as a host and return the path `/x`.
  - Absolute-form targets (`http://host/path`) are reduced to their path, then normalised.
  - Python 3.12's `http.server` already collapses *leading* slashes, so `//api/internal` arrives as `/api/internal` and gets 401. The test records that.
  - Route paths in the config must already be in this normal form, or they could never match, so they're rejected at startup.
- **Limits of the path normalisation:**
  - Matching is case-sensitive. An upstream that matches paths case-insensitively and sits behind a broader open route could still be reached as `/API/internal`.
  - Double encoding (`%2569`) is kept as-is. Only an upstream that decodes twice would treat it as `i`.
  - `;` path parameters (`/api/internal;x`) aren't interpreted.

  The schema can't express rules for these, and the right behaviour depends on the upstream. The general advice holds: don't put a broader unauthenticated route in front of the same upstream as a protected one.
- **The client timeout is per read, not per request (corrected).** Earlier notes claimed the 60-second socket timeout stopped slow clients from holding threads. That was wrong. `CLIENT_IDLE_TIMEOUT_SECONDS` limits each individual `recv()`, so it only catches a client that goes *completely* silent. A slow client ("slowloris") that sends one byte every 59 seconds can hold a thread indefinitely, because each byte resets the timer. That covers headers (read line by line) and bodies (read in pieces). `ThreadingHTTPServer` also starts a thread per connection with no cap, so many such clients can exhaust threads and memory. Proper fixes are a total deadline for reading headers and body, plus a bounded worker pool or connection limit. In production this is usually handled by a hardened edge proxy or load balancer in front. Listed in "Next steps".

## Config handling

- The YAML is parsed into frozen dataclasses once, at startup. A malformed config stops the gateway with exit code 2 and a message naming the exact field, for example `routes[1].upstream.timeout: invalid duration '5x'`. It fails at startup rather than on the first request.
- Durations accept `ms`, `s`, `m`, `h`, or a bare number of seconds. Zero and negative values are rejected.
- Unknown keys produce a warning and are otherwise ignored. A typo then shows up in the logs without making an otherwise valid config fail to load.
- Each route specifies exactly one of `upstream.url` or `upstream.targets`. A single `url` is stored as a one-target list, so the rest of the code only deals with target lists.
- Duplicate route paths are rejected, because which one should win would be ambiguous.
- Trailing slashes on route paths are removed, so `/svc/` and `/svc` behave the same.

## Fallback behaviour for sections not yet enforced

The whole supplied config must load, including features that aren't built yet. My rule: **fail closed for security features and fail open for everything else.** Each of these is logged at startup so nothing is silently ignored.

| Section | Behaviour until built |
|---|---|
| `auth` | *(Now implemented.)* Until it was built, the route returned **503** `{"error": "feature_unavailable"}` so a protected upstream was never exposed without its check. |
| `rate_limit` / `global_rate_limit` | *(Now implemented.)* Until it was built, limits were parsed and validated but not enforced. |
| Multiple `targets` | *(Now implemented.)* Until it was built, all traffic went to the first target. |
| `retry`, `circuit_breaker`, `request_transform`, `response_transform`, `health_check` | Accepted as raw data and ignored. Requests are tried once and passed through unchanged. |

## Current state

| Feature | Status |
|---|---|
| Config loading and validation (with field-level errors) | Done |
| Port, CLI argument / environment variable, `/health` | Done |
| Proxying, 404, 405 | Done |
| `strip_prefix` | Done |
| `global_timeout`, per-route `timeout` (total deadline) | Done |
| 502/504 error mapping | Done |
| `auth` (API key) | Done |
| `rate_limit` / `global_rate_limit` (fixed and sliding window, `per: ip` and `per: global`) | Done |
| Load balancing (`targets`, `balance`: `round_robin` and smooth `weighted_round_robin`) | Done. Unhealthy targets are not skipped (no health checks yet). |
| `retry`, `circuit_breaker`, transforms, `health_check` | Accepted and ignored, with a startup warning |

## Testing approach

Integration tests run over real sockets: a real gateway in front of real mock upstreams (`mock_upstream.py`), each started on an ephemeral port. Coverage:

- The supplied `gateway.yaml`, with mocks started on whatever upstream ports it lists.
- An alternative YAML file with different paths, ports, methods, timeouts and base paths.
- The actual `python -m gatewaykit` entry point, started as a subprocess.

Unit tests cover config parsing, the router, path rewriting, the rate limiters (using a fake clock, plus thread-race tests), and the balancers (exact pick sequences and concurrent selection).

## Next steps (beyond the planned milestones)

- **Health-aware balancing:** implement `health_check` (active probes) and passive failure counting, and have balancers skip unhealthy targets. Pair it with `retry` so a failed attempt goes to a different target.
- **Upstream connection pooling with keep-alive.** Opening a TCP connection per request is the biggest latency cost.
- **Streaming bodies** for routes without transforms, so large responses aren't held in memory.
- **Defend against slow clients:** a total deadline for reading request headers and body, plus a cap on concurrent connections or a bounded worker pool. Today only per-read idle timeouts exist (see "Request hardening").
- **An outer per-IP limit on auth failures** for routes with `per: global` limits, where auth runs before the shared bucket.
- **Graceful shutdown** that drains in-flight requests.
- **Cap the number of rate-limit buckets per limiter** (evicting the least recently used), so an attacker rotating through many source IPs can't grow memory within a single window.
- **Trusted-proxy configuration** so `per: ip` can use the real client IP when the gateway sits behind a load balancer.
- **Structured access logs and metrics** (latency per route, upstream error rates).
