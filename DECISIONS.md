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
| `auth` | Parsed and validated. The route returns **503** `{"error": "feature_unavailable"}` so a protected upstream is never exposed without its check. |
| `rate_limit` / `global_rate_limit` | Parsed and validated, but not enforced. |
| Multiple `targets` | All traffic goes to the first target. |
| `retry`, `circuit_breaker`, `request_transform`, `response_transform`, `health_check` | Accepted as raw data and ignored. Requests are tried once and passed through unchanged. |
