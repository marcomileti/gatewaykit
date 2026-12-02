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
- **No locks are held around network calls.** Nothing in the proxy path uses shared mutable state, so slow upstreams only block their own threads (`test_slow_upstream_does_not_block_other_requests`). The rate limiter and balancer will follow the same rule: hold the lock only to update counters, never during I/O.

## API key auth

- **A missing key and a wrong key both return 401** `{"error": "unauthorized"}`. I used 401 rather than 403 because the client hasn't authenticated at all. The two cases share a status code so the response doesn't reveal whether a given key exists, though the messages differ to help legitimate callers debug.
- **Keys are compared in constant time.** `hmac.compare_digest` is run against *every* configured key with no early exit, so response timing reveals neither a partial match nor which key matched.
- **The key header is removed before forwarding.** Upstreams never see client credentials, so a leaky upstream log can't expose them.
- **The header name comes from the config and is matched case-insensitively.** Values are case-sensitive and must match exactly; there's no trimming.
- **Routing runs before auth,** so 404 and 405 come back before any key is checked. Those answers depend only on the public route table, so they reveal nothing about keys.
- **No fallback is needed any more.** Config validation only accepts `type: api_key`, so an unknown auth type such as `jwt` fails at startup. A route that asks for authentication can therefore never be served without it.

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
| `rate_limit` / `global_rate_limit` | Parsed and validated, but not enforced. |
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
| `rate_limit` / `global_rate_limit` | Parsed only. Next milestone. |
| Load balancing (`targets`, `balance`) | Parsed; all traffic goes to the first target |
| `retry`, `circuit_breaker`, transforms, `health_check` | Accepted and ignored, with a startup warning |

## Testing approach

Integration tests run over real sockets: a real gateway in front of real mock upstreams (`mock_upstream.py`), each started on an ephemeral port. Coverage:

- The supplied `gateway.yaml`, with mocks started on whatever upstream ports it lists.
- An alternative YAML file with different paths, ports, methods, timeouts and base paths.
- The actual `python -m gatewaykit` entry point, started as a subprocess.

Unit tests cover config parsing, the router, and path rewriting.

## Next steps (beyond the planned milestones)

- **Upstream connection pooling with keep-alive.** Opening a TCP connection per request is the biggest latency cost.
- **Streaming bodies** for routes without transforms, so large responses aren't held in memory.
- **Graceful shutdown** that drains in-flight requests.
- **Structured access logs and metrics** (latency per route, upstream error rates).
