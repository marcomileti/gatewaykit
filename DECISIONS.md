# DECISIONS

Hello, Podium team! This file contains what I built, in what order, why, and what I left out. I kept this updated at each milestone. The commit history follows the same order.

## Current state

| Feature | Status |
|---|---|
| Config loading and validation (with field-level errors) | Done |
| Port, CLI argument / environment variable, `/health` | Done |
| Proxying, 404, 405 | Done |
| `strip_prefix` | Done |
| `global_timeout`, per-route `timeout` (total deadline, including connect) | Done |
| 502/504 error mapping | Done |
| Request hardening (framing, chunk sizes, path normalisation) | Done |
| `auth` (API key, with `WWW-Authenticate` challenge) | Done |
| `rate_limit` / `global_rate_limit` (fixed and sliding window, `per: ip` and `per: global`) | Done |
| Load balancing (`round_robin`, smooth `weighted_round_robin`) | Done. Unhealthy targets are not skipped (502 or 504 on their turns). |
| `retry`, `circuit_breaker`, transforms, `health_check` | Not implemented. Accepted and ignored, with a startup warning. |

## Prioritisation

The brief says a clean gateway that handles three features well beats a brittle one that half-handles six, and that a *different* config will be used for evaluation. Accordingly I ordered the work by two questions. What must work for anything else to matter? And what would be dangerous to get half-right?

| # | Work | Why at this point |
|---|---|---|
| 1 | **Config loading and validation** | Every feature reads it, and a second config will be used for testing. Building it first, generically, with field-level errors means nothing later can depend on the example's values. |
| 2 | **Baseline:** port, `/health`, proxying, 404, 405 | The five non-negotiable requirements. Nothing else counts if these fail. |
| 3 | **Prefix stripping, timeouts, 502/504 mapping** | Basic correctness and failure behaviour. Without timeouts, one slow upstream ties up gateway threads. This is the "what happens when an upstream is down?" question from the brief. |
| 4 | **API key auth** | A security boundary. Doing it early meant the fail-closed placeholder (below) was in place only briefly. |
| 5 | **Rate limiting** (fixed and sliding, global default, per-route override) | Explicitly called out in the evaluation criteria ("50 requests hit a rate-limited route simultaneously"). It needs careful locking, so it got a dedicated milestone and concurrency tests. |
| 6 | **Load balancing** (round robin, smooth weighted) | Valuable but not safety-critical. Started only once 1–5 were tested. |
| — | **Not built:** retry, circuit breaker, transforms, health checks | Each is a self-contained middleware or balancer extension (see "Architecture"). I chose depth and tests on 1–6 over shallow versions of these. |

Each milestone was committed only after its tests passed. Between milestones I ran live checks against real processes and had an independent AI reviewer (Agent 2) review the work. The fixes from those are their own commits, so the history shows what was found and when.

### Deliberate scope decisions

I deliberately stopped feature development after authentication, rate limiting, and load balancing were implemented. I spent the remaining time on independent review, regression testing, concurrency verification, and reproducibility rather than on maximising feature coverage.

- **Retries:** deferred because retrying non-idempotent requests can duplicate side effects, and multiple attempts must share one timeout budget.
- **Circuit breaker:** deferred because correct failure tracking and recovery, with state changing under concurrent requests, need their own implementation and testing.
- **Health checks:** deferred because background monitoring and health-aware target selection introduce more shared state and lifecycle management.
- **Request and response transformations:** deferred because incorrect transformations can silently change application semantics or corrupt payloads.

The architecture was designed to accommodate these features later. I prioritised a smaller set of well-tested features over a broader implementation with weaker correctness guarantees.

## Architecture

```
socket ─► server.py ─► gateway.py ─────────► route pipeline ─────────► proxy.py ─► upstream
          parse and    /health, router       [middleware...]           terminal handler
          frame HTTP   404/405, 500 guard    built once per route      (+ balancer.py)
```

- **`server.py` handles the HTTP wire protocol and nothing else.** It parses and normalises the request target, reads request bodies (Content-Length or chunked) with strict validation (see "Request hardening"), enforces the body size limit, and always writes an exact `Content-Length`. It uses `ThreadingHTTPServer` with HTTP/1.1 keep-alive.
- **`gateway.py` dispatches requests and doesn't touch sockets.** `Gateway.handle(Request) -> Response` answers `/health` itself, resolves the route, and runs that route's pre-built handler. Any exception that escapes a pipeline becomes a 500 and is logged.
- **`pipeline.py`:** a middleware is a plain callable `(request, next_handler) -> Response`. `chain()` wraps the middlewares around the proxy. I chose this over a class hierarchy, a plugin registry, or a separate before/after hook system because it's the smallest abstraction that still covers every feature in the schema:
  - **Short-circuit** by returning a response without calling `next_handler`: auth, rate limiting, an open circuit breaker.
  - **Wrap the call**: retry, circuit-breaker bookkeeping.
  - **Change the request or response**: transforms.

  Most additional middleware features can be integrated by adding a callable in `gatewaykit/middleware/` and registering it in `build_route_handler`, along with the config validation and tests it needs. This keeps feature-specific logic separate from the HTTP server and the routing layer.
- **Each route's handler is built once at startup.** Each feature's state belongs to the object for that route, never to a global: rate-limit buckets (`RateLimit`), balancer position (`UpstreamProxy.balancer`), and later breaker state.
- **`router.py`:** the longest matching prefix wins, matching only on whole path segments, so `/api/users` does not match `/api/usersettings`. Order in the config doesn't matter. If the longest matching route doesn't allow the method, the answer is 405, even when a shorter route would allow it: the most specific route owns the path.
- **Header handling:** headers are kept as lists of `(name, value)` pairs, so duplicates such as multiple `Set-Cookie` headers survive. Hop-by-hop headers are removed in both directions, including any named in the `Connection` header.
- **Locks:** state shared between requests (limiter buckets, balancer position) is changed only under that object's lock. **No lock is ever held during network I/O.** Each lock is taken and released inside a single method (`hit()`, `choose()`) before the request moves on.

## Baseline decisions

- **Port:** the gateway listens on `gateway.port` from the config, or 8080 if it's missing. `--port` overrides it (tests use this). The config path comes from the command-line argument or the `GATEWAYKIT_CONFIG` environment variable.
- **`/health` always belongs to the gateway**, even if a configured route such as `/` would match it. `GET` and `HEAD` are allowed; other methods get 405.
- **Error responses are JSON:** `{"error": "<code>", "message": "..."}`. 405 responses include an `Allow` header.
- **Request paths are normalised before routing.** Ambiguous spellings are rejected with 400. See "Request hardening".
- **Forwarded headers:** the gateway sets `Host` to the upstream's address, appends the client IP to `X-Forwarded-For`, and sets `X-Forwarded-Host` and `X-Forwarded-Proto`.
- **Response bodies are fully buffered, not streamed.** This is simpler, it guarantees an exact `Content-Length`, and response transforms would need the whole body anyway. The cost is memory use and latency on very large responses (see "Next steps").
- **One upstream connection per request**, closed in `finally` on every code path. There's no connection pooling (see "Next steps").
- **Limits:** request bodies are capped at 10 MiB (larger ones get 413) and upstream response bodies at 50 MiB (larger ones get 502). The listen backlog is raised from 5 to 128 to better absorb bursts of concurrent connections. That makes refused connections less likely, but it doesn't limit active connections or worker threads.

## Prefix stripping, timeouts, upstream errors

- **`strip_prefix`:** the route prefix is cut off on a whole-segment boundary, so `/api/products/123` becomes `/123`, and `/api/products` on its own becomes `/`. The query string is always kept. If an upstream URL has its own path (`http://host/v2`), that path is added in front: `/v2/123`.
- **The timeout is a shared deadline for the upstream exchange,** not an independent timeout for each read. `upstream.timeout` overrides `gateway.global_timeout`. Connecting, sending, waiting for headers, and reading the response body all share this budget. Before each socket operation the proxy controls, the socket timeout is set to the time remaining. This stops a slowly trickling response from getting a fresh timeout on every read (`test_timeout_is_a_total_deadline_not_per_read`). DNS resolution is a documented exception (below).
- **Error mapping:**
  - Deadline exceeded → **504** `gateway_timeout`.
  - Connection refused, reset, DNS failure, malformed or cut-off reply, or a body over 50 MiB → **502** `bad_gateway`.
  - The upstream's own 4xx or 5xx responses pass through unchanged, because the client should see the upstream's actual error.
  - Every failure is logged with the upstream, method and path.
- **Connecting also counts against the deadline** (found by live testing). Python's `socket.create_connection` applies its timeout to *each* address a hostname resolves to, one after another. So `localhost` (which resolves to both `::1` and `127.0.0.1`) could take twice the route timeout. The proxy uses its own connect function that gives each address attempt only the time left. DNS lookup itself is still not time-limited, because the standard library offers no timeout for it. That is acceptable for the IP and `localhost` upstreams used here.
- **Listening on IPv6 and IPv4 by default** (found by live testing). The gateway binds `::` with IPv4 also accepted, and falls back to `0.0.0.0` if IPv6 isn't available. The mock upstream's `host="::"` option behaves the same way (`tests/test_mock_upstream.py`), except that a port already in use is reported, never retried on IPv4. With IPv4 only, a client that resolves `localhost` to `::1` first stalled for about 2 s per request on Windows. A live test measured this before the fix: every request was about 2 s slow.
- **An observed platform-specific behaviour:** on the Windows development machine, connecting to a port nobody is listening on takes about 2 s per address. A plain `socket.connect()` shows the same delay. So a dead `localhost` upstream can take about 4 s to return 502, when the route's timeout allows that long. Connection attempts share the route's remaining timeout budget. Refused connections may behave differently on other operating systems; I haven't measured the timing on Linux or macOS.
- **Slow upstreams don't block other requests.** The proxy path has no shared mutable state apart from the balancer's brief `choose()`, so a slow upstream only occupies its own thread (`test_slow_upstream_does_not_block_other_requests`).

## API key auth

- **A missing key and a wrong key both return 401** `{"error": "unauthorized"}`. I used 401 rather than 403 because the client hasn't authenticated at all. The two cases share a status code so the response doesn't reveal whether a given key exists, though the messages differ to help legitimate callers debug.
- **Every 401 includes a `WWW-Authenticate` challenge,** because RFC 9110 §11.6.1 requires one. API keys have no registered scheme, so it uses the common form `ApiKey header="<configured header>"`, which tells the client where to send the key. The header name is escaped as a quoted string. Successful responses have no challenge.
- **Key comparison mitigates timing leaks.** `hmac.compare_digest` is run against *every* configured key with no early exit. This reduces timing differences caused by a partial match or by where the matching key sits in the list. It defends against comparison-based timing attacks; it doesn't make the whole HTTP request take constant time.
- **The key header is removed before forwarding, including every duplicate** (matched case-insensitively). This keeps the client's credential out of upstream request logs. If a client sends the header more than once, the first value is the one checked. Rejecting duplicate credential headers outright would be a stricter policy to consider for production.
- **The header name comes from the config,** must be a legal HTTP header name (checked when the config loads), and is matched case-insensitively. Values are case-sensitive and must match exactly; there's no trimming.
- **Routing runs before auth,** so 404 and 405 come back before any key is checked. Those answers depend only on the public route table, so they reveal nothing about keys.
- **No fallback is needed.** Config validation only accepts `type: api_key`, so an unknown auth type such as `jwt` fails at startup. A route that asks for authentication can therefore never be served without it.

## Rate limiting

- **Each route has its own limiter.** A route without a `rate_limit` gets its *own* limiter built from `global_rate_limit`; it does not share a bucket with other routes. "Applied to all routes" reads most naturally as "each route gets this limit". A single gateway-wide bucket would let traffic to one route use up the limit for every other route.
- **Overrides replace the global limit.** A route's `rate_limit` replaces the global settings entirely (no field-by-field merging) and can be stricter or looser.
- **`rate_limit: null` (or leaving the key out) inherits** `global_rate_limit`. YAML `null` means "not set", not "unlimited" (`test_rate_limit_null_inherits_global_limit`). There is no per-route way to turn limiting off when a global default exists, because the schema doesn't define one. With no global default and no override, the route is unlimited.
- **Bucket keys:** `per: ip` uses the client's socket address. `X-Forwarded-For` is ignored because any client can set it to anything. `per: global` uses one shared key for the route. Behind a trusted load balancer you'd configure which proxies to trust and use the real client IP they report. That's left out because the schema has no way to express it.
- **IPv4 clients are normalised.** On the dual-stack socket an IPv4 client appears as `::ffff:1.2.3.4`. The server converts it back to `1.2.3.4`, so per-IP limits and `X-Forwarded-For` see one consistent address (`test_ipv4_and_ipv6_clients_get_separate_budgets`).
- **Fixed window:** a counter for each key in windows lined up on the clock, `[k·W, (k+1)·W)`. It's cheap, but it allows up to 2× the limit in a short burst that straddles a boundary. A unit test documents this deliberately.
- **Sliding window:** an exact log of the timestamps of accepted requests for each key. A request accepted at `t` stops counting at exactly `t + W`. There is no boundary burst, and rejected requests don't use up capacity. Memory is O(limit) for each active key, which is fine for typical gateway limits (tens to hundreds). For very large limits I'd switch to the sliding-window *counter* approximation (two counters per key).
- **Thread safety:** each limiter has one lock. `hit()` reads the clock, checks the limit, and records the request inside a single locked step. The lock covers only dictionary and deque operations, and it's released before the middleware calls the rest of the pipeline. Reading the clock *inside* the lock matters (see the appendix, "Review findings"): it means time only moves forward from one locked section to the next. Tests:
  - A barrier releases 50 threads onto a limit of 10, ten rounds per strategy: exactly 10 get through every time.
  - 100 threads across 5 keys: each key gets exactly its limit.
  - 50 concurrent HTTP requests end to end: exactly 10 responses with 200, 40 with 429, and the mock upstream's counter shows exactly 10 requests reached it.
- **One lock per limiter, not finer-grained locking.** Most work inside the locked section is small dictionary and deque updates, though the periodic bucket cleanup costs more. One lock per limiter keeps synchronisation simple. Per-key or striped locks would be worth considering if profiling showed real contention at higher traffic.
- **Expired-bucket cleanup:** at most once per window, `hit()` removes buckets that no longer count: an old fixed window, or a sliding log whose newest entry has expired. Idle clients therefore can't build up without limit. The cost is O(buckets) once per window. The number of buckets within one window is not capped (see "Next steps").
- **Rejection:** 429 with `{"error": "rate_limited", "retry_after": N}` and a `Retry-After: N` header, where N is the seconds until a request would be accepted, rounded up, minimum 1. Accepted responses carry `X-RateLimit-Limit` and `X-RateLimit-Remaining`.
- **Upstream `X-RateLimit-*` headers are replaced.** The gateway's limit is the one the client is actually subject to. So on accepted responses, every `X-RateLimit-*` header from the upstream is removed (any capitalisation, including ones the gateway doesn't set, such as `X-RateLimit-Reset`) before the gateway's own are added. Clients never see two conflicting values.
- **Whether rate limiting runs before or after auth depends on `per`.** 404 and 405 are decided before any route pipeline runs, so they never count either way.
  - **`per: ip` → rate limit first.** Failed key guesses use up the guesser's own bucket, which throttles key guessing. Remaining risk: a legitimate client sharing an IP with a guesser (behind NAT, for example) can be throttled along with it.
  - **`per: global` → auth first.** Otherwise unauthenticated callers could drain the route's single shared bucket and lock out every legitimate client. This applies whether the `per: global` limit is the route's own or inherited from the global default. The cost is that key guessing on such routes isn't rate-limited by the gateway. Constant-time comparison and long random keys limit that risk.
- **Tests use a fake clock** to check exact boundaries: the fixed window resets at exactly `k·W`, and a sliding entry expires at exactly `t + W`. Integration tests use 1-hour windows, so a burst is very unlikely to cross a fixed-window boundary. The test for the supplied `orders` route (10 s window) times its burst so it doesn't cross one.

## Load balancing

- **The strategy follows `balance`:** `round_robin` → `RoundRobin`, `weighted_round_robin` → `SmoothWeightedRoundRobin`. A route with one target (`url`, or a one-item `targets` list) uses `SingleTarget`, which has no state and no lock. `balance` defaults to `round_robin` when omitted.
- **`round_robin` ignores weights, with a warning.** That's the literal meaning of plain round robin, and the config gives each strategy its own name. A config that wants weights asks for `weighted_round_robin`. The spec doesn't say `round_robin` should use weights, so I kept this behaviour. But a route with `round_robin` and any weight other than 1 now logs a startup warning naming the route and its weights and suggesting `weighted_round_robin`, so the even split is never a surprise (`test_round_robin_with_weights_warns_at_startup`). Weights must be integers ≥ 1; zero is rejected when the config loads.
- **Weighted uses smooth weighted round robin** (nginx's algorithm) rather than repeating each target `weight` times in a row. Each pick adds every target's weight to a running score, picks the highest score (ties go to the earliest target in the config), and subtracts the total weight from the winner. Over any run of `sum(weights)` picks, each target gets exactly `weight` turns, and they're spread out: 3:1 gives `A A B A`, not `A A A B`, so the lighter target never waits a whole block. Tests check nginx's reference sequence for 5:1:1 and exact shares for several weight sets.
- **Cost:** selection is O(n) per request for n targets, with O(n) score state; plain round robin is O(1). Smooth weighted round robin gives a predictable spread with a simple implementation, which suits the small upstream groups a gateway like this expects.
- **Each route has its own balancing state.** Each route's `UpstreamProxy` builds its own balancer at startup, so two routes listing the same URLs rotate independently. The test alternates requests between two such routes: with one shared rotation, one route would always get target A and the other always B (`test_routes_balance_independently`).
- **Only accepted requests take a turn.** The balancer is called from the proxy at the end of the pipeline. A request rejected with 401 (auth) or 429 (rate limit) never reaches `choose()`, so it doesn't advance the rotation. Integration tests use an odd number of rejections, so a rotation that wrongly advanced would send the next accepted request to the other target (`test_rejected_auth_requests_do_not_advance_rotation`, `test_rate_limited_requests_do_not_advance_rotation`).
- **Thread safety:** each balancer has one lock, held only while it reads and updates its rotation position or scores. `UpstreamProxy` calls `choose()` and gets the target after the lock is released, so all network I/O runs unlocked. The evidence comes in two kinds:
  - **Deterministic lock tests (the real guard).** Test versions of the balancers check, on *every* read and write of their rotation state, that the lock is held (`test_round_robin_reads_and_writes_rotation_only_under_lock`, `test_smooth_weighted_reads_and_writes_scores_only_under_lock`). Sanity tests confirm the checks fail when state is touched without the lock. A mutation check (a `choose()` that skips the lock) was caught by both.
  - **Stress and integration tests (supporting evidence, not proof).** 50 threads × 60 picks give the exact totals correct locking predicts. 40 concurrent HTTP requests on a 3:1 route split exactly 30/10, both in what clients received and in what the mocks counted. Four 1-second upstream calls through one balancer finish in about 1 s, not 4 s, so the lock isn't held during the upstream call. Passing runs are consistent with no races, but thread scheduling and the GIL can hide a race, which is why the deterministic tests exist. The concurrent tests use a helper that collects every response, re-raises any worker exception, and checks every status. A crashed request can't silently disappear from the results.
- **For the supplied config,** `/api/products` sends `A A B A …` across `:3003`/`:3004`. 80 real requests reach them exactly 60/20, and `strip_prefix` applies on both targets. (80, not more, keeps the test under the supplied global default of 100 requests per IP per minute.)
- **Limitation: unhealthy targets are not skipped.** `health_check` and `retry` aren't implemented, so a failing target keeps getting its turns, and each of those requests fails (`test_failed_target_is_not_skipped`). The other targets are unaffected.
  - **What the client sees depends on how the target fails.** An unreachable target returns **502**, whether the connection is refused or reset. A target that accepts the connection but hangs returns **504** once the route's timeout runs out (5–30 s with the supplied config). How long a refused connection takes varies by operating system. A hanging upstream also holds a gateway thread for as long as the request waits.
  - **How often requests fail depends on the weights.** With `weighted_round_robin`, a failing target with weight `w` fails `w / sum(weights)` of the route's requests. On the supplied `/api/products` route, a dead `:3003` (weight 3) fails 75% of requests, and a dead `:3004` (weight 1) fails 25%. With `round_robin`, each of `n` targets fails `1/n` of requests, whatever its configured weight.
  - Passive failure tracking plus `health_check` would let the balancer skip unhealthy targets. That's the natural next step, and the `Balancer.choose()` interface leaves room for it.

## Request hardening

These details are the server-side fixes from the review (see "Appendix: Review findings and regression tests"). The tests are in `tests/test_request_hardening.py`.

- **Chunk sizes must be strictly hex digits.** Python's `int(x, 16)` accepts `-1`, `-5`, `+5`, `0x5` and `5_0`. Negative sizes went wrong in two ways:
  - A chunk size of `-1` made `rfile.read(-1)` read until the client closed the connection, so one request could pin a server thread.
  - Any other negative size, such as `-5`, made `read()` raise `ValueError` ("read length must be non-negative or -1"). The connection was dropped with no HTTP response and the error went to the server's error handler.

  Chunk sizes must now be 1–16 hex digits, optionally followed by `;extensions`. Anything else gets 400.
- **Framing headers must be single and well-formed.** If the gateway and an upstream could disagree on where a body ends, that is a request-smuggling risk. The server rejects all of these with 400:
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
- **The client timeout is per read, not per request.** `CLIENT_IDLE_TIMEOUT_SECONDS` (60 s) limits each individual `recv()`, so it only catches a client that goes *completely* silent. A slow client ("slowloris") that sends one byte every 59 seconds can hold a thread indefinitely, because each byte resets the timer. That covers headers (read line by line) and bodies (read in pieces). `ThreadingHTTPServer` also starts a thread per connection with no cap, so many such clients can exhaust threads and memory. Proper fixes are a total deadline for reading headers and body, plus a bounded worker pool or connection limit. In production this is usually handled by a hardened edge proxy or load balancer in front. (An earlier version of this file wrongly claimed the timeout stopped slow clients.)

## Config handling

- The YAML is parsed into frozen dataclasses once, at startup. A malformed config stops the gateway with exit code 2 and a message naming the exact field, for example `routes[1].upstream.timeout: invalid duration '5x'`. It fails at startup rather than on the first request.
- Durations accept `ms`, `s`, `m`, `h`, or a bare number of seconds. Zero and negative values are rejected.
- Unknown keys produce a warning and are otherwise ignored. This keeps config loading flexible while making unrecognised settings visible. The trade-off is that a misspelled field doesn't stop startup. For production I'd consider a strict mode that rejects unknown keys.
- Each route specifies exactly one of `upstream.url` or `upstream.targets`. A single `url` is stored as a one-target list, so the rest of the code only deals with target lists.
- Duplicate route paths are rejected, because which one should win would be ambiguous.
- Trailing slashes on route paths are removed, so `/svc/` and `/svc` behave the same. Route paths may not contain `%`, `\`, `//` or dot segments (see "Request hardening").
- `auth.header` must be a valid HTTP header name. Spaces, colons, non-ASCII characters and CR/LF are rejected.
- Optional sections set to `null` are treated as absent: `rate_limit: null` inherits the global limit, and `auth: null` means no auth.

## Fallback behaviour for unimplemented sections

The supplied config must load even though it contains sections outside the implemented scope. For this assessment, the config loader accepts those optional sections and logs a warning at startup that they aren't enforced.

Authentication was treated differently during development: routes that required it were unavailable until the check was implemented. In production, whether an unsupported feature should stop startup would depend on the deployment's security and availability requirements.

| Section | Behaviour |
|---|---|
| `retry`, `circuit_breaker`, `request_transform`, `response_transform`, `health_check` | Accepted as raw data (it must be a mapping) and ignored, with a warning at startup. Requests are tried once and passed through unchanged. |
| `auth` (history) | Before auth was built, routes that configured it returned **503** `feature_unavailable`, so a protected upstream was never exposed without its check. |
| `rate_limit`, multiple `targets` (history) | Before they were built: limits were parsed but not enforced, and all traffic went to the first target. |

## Testing approach

One command, `python -m pytest`, runs the whole suite: 289 tests in about 22 s. The tests need nothing outside the repo. **None were skipped on the development machine** (Windows 11, CPython 3.12). On other machines a few tests can skip, always with a reason: the supplied-config tests if ports 3001–3006 are busy, and IPv6 tests on hosts without IPv6 or dual-stack sockets.

**Clean installation check.** I also verified the submission from a fresh local clone, with the development virtual environment out of reach. Following the README's Windows instructions, the dependencies installed and all 289 tests passed, none skipped. I then followed the README's startup steps and checked four things over real HTTP: `/health`, forwarding on the weighted route with the prefix stripped, requests with and without a valid key, and a wrong method getting 405. This shows the repository works outside my own development environment.

- **Integration tests over real sockets:** a real gateway in front of real mock upstreams (`mock_upstream.py`). The mocks echo requests and provide slow, slow-drip, chunked, dropped-connection and fixed-status endpoints, plus a request counter used to prove that rejected requests never reach the upstream.
- **Three kinds of config:**
  - The supplied `gateway.yaml`, with mocks started on the ports it lists (13 tests, plus the supplied 3:1 balancing test).
  - An alternative YAML file with different paths, ports, methods, timeouts and base paths.
  - Many small inline configs.
- **The real entry point** `python -m gatewaykit` is tested as a subprocess: config path from the command line and from the environment variable, and exit code 2 on a bad config.
- **Raw-socket tests** send malformed HTTP that `http.client` would refuse to send.
- **Unit tests** cover config parsing, the router, path rewriting, the rate limiters (fake clock, clock read under the lock, thread races) and the balancers (exact pick sequences, deterministic lock-held checks, concurrent selection).
- **Concurrency tests are supporting evidence, not proof.** Exact totals under 50 threads are what correct locking predicts, but scheduling can hide a race. So each lock-protected component also has a deterministic test that checks its state is only touched under the lock (`test_clock_is_read_under_the_lock`, the balancer lock tests).
- **Python versions:** tested on CPython 3.12 (Windows 11). Expected to work on 3.10 or newer, because the code uses `from __future__ import annotations` and no APIs newer than 3.10. That hasn't been tested on 3.10, 3.11, Linux or macOS.
- **Avoiding flaky tests:** windows are long wherever exact counts are asserted. The concurrency and hardening tests were rerun several times during development, and the full suite three times after the two agents' work was combined, with identical results.

## How I used AI tools

I used Claude Code throughout, in two separate sessions, with me directing and approving all the work:

- **Agent 1**, the implementing session, wrote the gateway, the tests and these documents.
- **Agent 2**, a separate Claude Code session, acted as the independent reviewer. It also implemented one round of auth and rate-limit follow-ups.
- **ChatGPT** was an advisory tool. I used it for architectural planning and milestone prioritisation, for interpreting review findings, for coordinating the two Claude Code sessions, and for evaluating the final documentation. Its recommendations informed my decisions about scope, correctness, testing, and submission readiness.

Neither session acted on its own authority. I set the scope and constraints of each step, passed review findings between sessions, approved each milestone before work moved on, and decided when to commit.

1. **Plan before code.** The first prompt asked for an architecture, an implementation order, assumptions and a testing strategy, with no code ("Do not implement yet"). Implementation started only after I approved the plan, with extra requirements added at that point.
2. **Gated milestones.** Each instruction named the milestone, constraints (no proxy libraries, nothing hardcoded from the example config, locks never held during I/O), and a **stop point**: "stop after X and report". At each stop I reviewed the report, test results and commits before approving the next step. Every milestone was committed separately after its tests passed.
3. **Verification beyond unit tests.** I asked for verification against real processes with real HTTP, not just pytest. That surfaced the per-address connect timeout and the dual-stack stall, both invisible in the in-process tests.
4. **Independent AI review.** Agent 2, a separate Claude Code session, reviewed Agent 1's work three times: request handling and rate limiting, then load balancing, then the documentation. I read each set of findings and passed them to Agent 1 as a targeted list ("keep changes targeted, avoid rewrites"). Each finding was fixed with a regression test, or documented where a fix would be out of scope. The findings and their tests are listed in "Appendix: Review findings and regression tests".
5. **Two sessions in parallel.** Agent 2 also implemented the auth and rate-limit follow-ups while Agent 1 built load balancing at the same time. I set explicit rules:
   - Each agent owned specific files and must not edit the other's.
   - No `git add .`: only explicit-path staging.
   - Agent 1 added its own load-balancing test file instead of touching shared helpers.
   - The combined test run waited until both agents had committed.

   One existing supplied-config test relied on load-balancing order. Agent 1 flagged it instead of editing a file it didn't own. Agent 2's commit made that test independent of order.
6. **Checking the AI's claims.** The agents were told to report what actually happened and to fix failures before moving on. Things that caught them out, and were corrected:
   - a test that could never fail;
   - a test whose comment claimed more than it checked, and another whose comment described the wrong failure pattern;
   - stress tests described as proof of race freedom when they are only evidence;
   - documentation that overstated slow-client protection;
   - an expected status that turned out to be wrong because of standard-library behaviour (`//` collapsing).

My role was to direct implementation priorities, evaluate the agents' findings, approve architectural decisions, and decide when the implementation was tested well enough to move on. The AI tools sped up implementation and verification; the scope decisions and acceptance criteria stayed under my direction.

## Next steps

There's a difference between completing the remaining assessment features and hardening the gateway for production, so I've listed them separately.

**Completing feature coverage**

1. **Health-aware balancing:** active health probes plus passive failure tracking, so unhealthy upstreams drop out of selection.
2. **Retries:** bounded retry policies that respect the original request's deadline and don't repeat non-idempotent operations.
3. **Circuit breaker:** failure tracking under the lock, with the standard closed/open/half-open state machine and controlled recovery.
4. **Request and response transformations:** validated transformations in the middleware pipeline, with correct handling of headers and bodies.

**Production hardening**

1. **Bound incoming resource use:** a total deadline for reading each request, plus a cap on connections or worker threads, to protect against slow clients and resource exhaustion.
2. **Bound rate-limiter memory:** a maximum bucket count, with an eviction or rejection policy that doesn't let clients escape active limits.
3. **More protection for auth:** an outer per-IP limit on failed attempts for routes with global rate limits.
4. **Trusted-proxy configuration:** let per-IP limits use verified client addresses behind trusted infrastructure.
5. **Connection management:** evaluate upstream connection pooling and keep-alive to avoid opening a new connection for every request.
6. **Streaming:** stream request and response bodies where full buffering isn't needed.
7. **Observability and lifecycle:** structured access logs, per-route and upstream-health metrics, and graceful shutdown.

These were deliberately deferred so the implemented features could get dedicated correctness and concurrency testing, both unit and integration, within the assessment's time limit.

## Appendix: Review findings and regression tests

Problems the unit tests had missed came from live testing and two independent reviews. The five groups below are in the order the work happened. Each finding was fixed with a regression test, or documented where noted.

**1. Live testing against real processes** (gateway and mocks as separate processes, real HTTP, an upstream killed partway through):

| Finding | Fix | Regression test |
|---|---|---|
| Upstream connect could exceed the route timeout (timeout applied per resolved address) | Connect attempts share one total deadline | `test_connect_honours_total_deadline_across_addresses` |
| IPv4-only listener: about 2 s stall per request for clients resolving `localhost` to `::1` | Dual-stack listener, falling back to IPv4 | `test_default_bind_accepts_ipv4_and_ipv6` |
| After that change, IPv4 clients appeared as `::ffff:a.b.c.d`, splitting per-IP limits | Convert back to plain IPv4 | `test_client_ip_unwraps_ipv4_mapped_addresses`, `test_ipv4_and_ipv6_clients_get_separate_budgets` |

**2. Independent AI review of request handling and rate limiting** (by Agent 2, a separate Claude Code session acting as independent reviewer, distinct from Agent 1, the session that implemented the code):

| # | Finding | Fix | Regression test |
|---|---|---|---|
| 1 | Negative or malformed chunk sizes accepted. `-1` pinned a thread until the client disconnected; other negatives raised `ValueError` and dropped the connection with no response. | Strict 1–16 hex-digit chunk sizes | `test_malformed_chunk_sizes_rejected_quickly` (9 cases, including `-1` and `-5`) |
| 2 | Encoded or ambiguous paths could reach a protected upstream through an open route | `normalize_path` before routing; strict request-target parsing | `test_ambiguous_paths_cannot_reach_protected_upstream` (16 cases), `test_parse_request_target_does_not_treat_double_slash_as_host` |
| 3 | Duplicate or malformed framing headers accepted | Single headers only; plain-digit `Content-Length` | `test_ambiguous_framing_rejected` (10 cases) |
| 4 | Rate-limiter clock read outside the lock (a stale read could reset a fixed window) | Clock read under the lock | `test_clock_is_read_under_the_lock` |
| 5 | Unauthenticated traffic could drain a `per: global` bucket and lock everyone out | Auth runs before `per: global` limits | `test_unauthenticated_traffic_cannot_drain_a_global_bucket`, `test_inherited_global_limit_follows_the_per_global_auth_ordering` |
| 6 | Docs overstated slow-client protection | Corrected (see "Request hardening") | — |

**3. Follow-up hardening of auth and rate limiting** (implemented by Agent 2, the reviewer, while Agent 1 built load balancing):

| Change | Regression test |
|---|---|
| `WWW-Authenticate` on every 401, header name escaped | `test_rejected_requests_get_401_and_never_reach_upstream`, `test_challenge_quotes_the_header_name`, `test_successful_requests_carry_no_challenge` |
| All duplicate key headers removed before forwarding | `test_duplicate_key_headers_are_all_stripped` |
| Upstream `X-RateLimit-*` replaced, not duplicated | `test_upstream_rate_limit_headers_are_replaced_case_insensitively`, `test_upstream_rate_limit_headers_are_replaced_not_duplicated` |
| The concurrent-request test helper now reports worker failures. Before, a crashed request just went missing, so `set(statuses) == {200}` could pass with most requests failing. | `test_fire_concurrently_reports_failed_workers` |
| The supplied-config products test no longer depends on balancer position | (test change) |

**4. Independent AI review of load balancing** (Agent 2 reviewing Agent 1's balancer; fixed in the final pass):

| # | Finding | Fix | Regression test |
|---|---|---|---|
| 1 | Concurrency tests only showed correct totals. That doesn't prove state is changed under the lock, and the docs called it "no lost updates". | Deterministic tests that check, on every access, that rotation state is read and written with the lock held, plus sanity tests showing those checks fail when the lock is skipped. The stress tests are kept and described as supporting evidence, not proof. | `test_round_robin_reads_and_writes_rotation_only_under_lock`, `test_smooth_weighted_reads_and_writes_scores_only_under_lock`, `test_*_guard_detects_unlocked_access` |
| 2 | `round_robin` with weights silently splits traffic evenly | Startup warning naming the route and weights (behaviour unchanged) | `test_round_robin_with_weights_warns_at_startup` |
| 3 | Concurrent integration tests could lose a crashed worker and didn't check every status | `run_concurrently` helper: collects every result, re-raises worker exceptions, fails on a stuck worker. Tests check all statuses and what each client received. | `test_concurrent_requests_split_exactly_by_weight`, `test_selection_lock_is_not_held_during_upstream_calls`, `test_concurrent_selection_keeps_exact_totals` |
| 4 | No coverage that rejected requests leave the rotation alone | Integration tests with an odd number of 401 or 429 rejections | `test_rejected_auth_requests_do_not_advance_rotation`, `test_rate_limited_requests_do_not_advance_rotation` |
| 5 | The route-isolation test's comment described the wrong failure pattern | Comment corrected: with a shared rotation, one route would always get A and the other always B | `test_routes_balance_independently` |
| 6 | Docs didn't say how unhealthy targets fail | Documented 502 (unreachable) vs 504 (hanging, after the full timeout), and that the failure share is `w / sum(weights)` | — |

**5. Final consistency pass:**

- `auth.header` is now checked against RFC 9110's rules for header names when the config loads (`test_valid_auth_header_names_accepted`, plus invalid cases in `test_malformed_config_reports_location`).
- `rate_limit: null` inheritance is now documented and tested.
- I removed one misleading test. `test_fixed_window_never_resets_backwards` claimed to cover the stale-clock race, but its clock never moved, so it only re-checked an ordinary limit. The real guard is `test_clock_is_read_under_the_lock`.
