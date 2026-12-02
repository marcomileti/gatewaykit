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

- **`server.py` handles the HTTP wire protocol and nothing else.** It reads request bodies (Content-Length or chunked), enforces the body size limit, rejects requests that carry both `Transfer-Encoding` and `Content-Length` (a request-smuggling risk), and always writes an exact `Content-Length`. It uses `ThreadingHTTPServer` with HTTP/1.1 keep-alive and a 60-second idle timeout, so slow clients can't hold threads open indefinitely.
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
- **Paths containing `.` or `..` segments are rejected with 400**, including percent-encoded forms like `%2e%2e`. Without this, `/api/public/../internal` could match one route while the upstream resolves it to another.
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
- **No locks are held around network calls.** Nothing in the proxy path uses shared mutable state, so slow upstreams only block their own threads (`test_slow_upstream_does_not_block_other_requests`). The rate limiter follows the same rule (see "Rate limiting"), and the balancer will too.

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
- **Rate limiting runs before auth**, so failed key guesses count against the limit, which slows down key guessing. The trade-off: a client with a valid key behind the same IP as a key-guesser can be throttled. 404 and 405 are decided before any route pipeline runs, so they never count.
- **Tests use a fake clock** to check exact boundaries: the fixed window resets at exactly `k·W`, and a sliding entry expires at exactly `t + W`. Integration tests use 1-hour windows so a burst can never straddle a fixed-window boundary and make the test flaky. The test for the supplied `orders` route (10 s window) waits until the burst can't cross a boundary.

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
| Multiple `targets` | All traffic goes to the first target. |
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
| Load balancing (`targets`, `balance`) | Parsed; all traffic goes to the first target |
| `retry`, `circuit_breaker`, transforms, `health_check` | Accepted and ignored, with a startup warning |

## Testing approach

Integration tests run over real sockets: a real gateway in front of real mock upstreams (`mock_upstream.py`), each started on an ephemeral port. Coverage:

- The supplied `gateway.yaml`, with mocks started on whatever upstream ports it lists.
- An alternative YAML file with different paths, ports, methods, timeouts and base paths.
- The actual `python -m gatewaykit` entry point, started as a subprocess.

Unit tests cover config parsing, the router, path rewriting, and the rate limiters (using a fake clock, plus thread-race tests).

## Next steps (beyond the planned milestones)

- **Upstream connection pooling with keep-alive.** Opening a TCP connection per request is the biggest latency cost.
- **Streaming bodies** for routes without transforms, so large responses aren't held in memory.
- **Graceful shutdown** that drains in-flight requests.
- **Cap the number of rate-limit buckets per limiter** (evicting the least recently used), so an attacker rotating through many source IPs can't grow memory within a single window.
- **Trusted-proxy configuration** so `per: ip` can use the real client IP when the gateway sits behind a load balancer.
- **Structured access logs and metrics** (latency per route, upstream error rates).
