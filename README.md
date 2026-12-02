# GatewayKit

A lightweight, config-driven API gateway written in Python. It uses only the standard library for HTTP (`http.server`, `http.client`), plus PyYAML to read the config. No proxy or gateway frameworks are used.

## Prerequisites

- Python 3. **Tested** on CPython 3.12 on Windows 11. **Expected** to work on 3.10 or newer: the code uses `from __future__ import annotations` and no APIs newer than 3.10. That expectation is untested on 3.10, 3.11, Linux and macOS.
- PyYAML and pytest (listed in `requirements.txt`)

## Setup

From the repository root:

```bash
# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

```powershell
# Windows (PowerShell)
py -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If PowerShell refuses to run `Activate.ps1`, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once, then activate again. Once activated, `python` refers to the virtual environment's interpreter on every platform.

## Run

You need two terminals. **Activate the virtual environment in each one** (`source .venv/bin/activate`, or `.venv\Scripts\Activate.ps1` on Windows) before running these commands.

```bash
# Terminal 1: start mock upstreams on every upstream port listed in the config
python mock_upstream.py --config gateway.yaml

# Terminal 2: start the gateway (listens on gateway.port, 8080 in gateway.yaml)
python -m gatewaykit gateway.yaml
# options: --port N (override the config's port), --host ADDR, --log-level LEVEL
```

The config path can also come from the `GATEWAYKIT_CONFIG` environment variable:

```bash
GATEWAYKIT_CONFIG=gateway.yaml python -m gatewaykit         # Linux / macOS
```

```powershell
$env:GATEWAYKIT_CONFIG = "gateway.yaml"; python -m gatewaykit   # Windows PowerShell
```

Try it:

```bash
curl localhost:8080/health                                  # {"status": "healthy", "uptime_seconds": N}
curl localhost:8080/api/products/123                        # forwarded as /123, weighted 3:1 across :3003/:3004
curl localhost:8080/api/internal                            # 401 without a key
curl -H "X-API-Key: sk_live_abc123" localhost:8080/api/internal
curl -X POST localhost:8080/api/products                    # 405, Allow: GET
```

- **Listening address:** by default the gateway listens on all interfaces, IPv6 and IPv4 (falling back to IPv4 only if IPv6 isn't available). The mock upstreams do the same.
- **Bad config:** the gateway exits with code 2 and names the bad field, for example `routes[1].upstream.timeout: invalid duration '5x'`.
- **Unimplemented sections:** at startup it logs a warning for each config section it doesn't enforce.

## Tests

```bash
python -m pytest          # 289 tests, about 22 s
python -m pytest -o addopts="" -v   # list each test (pytest.ini sets -q)
```

Run the tests with the virtual environment activated. They need nothing outside the repo: they start real mock upstreams and real gateways on free ports and talk to them over real sockets.

- **Skipped tests:** none were skipped on the development machine. Some tests can skip on other machines, always with the reason shown (use `-rs` to list them):
  - the supplied-`gateway.yaml` tests, if ports 3001–3006 are busy;
  - a few IPv6 tests, if the host has no IPv6 or no dual-stack sockets.
- **Coverage:** the supplied config, an alternative config, the CLI entry point (run as a subprocess), malformed HTTP sent over raw sockets, and concurrency (for example, 50 simultaneous requests against a limit of 10).

## Config feature checklist

- [x] `gateway.port`; config path from a command-line argument or `GATEWAYKIT_CONFIG`; strict validation with field-level errors
- [x] `GET /health`, always answered by the gateway
- [x] Routing by longest matching prefix on whole segments; 404 for no match; 405 with an `Allow` header for a wrong method
- [x] `strip_prefix` (query string kept; an upstream URL's own path is added in front)
- [x] `global_timeout` and per-route `upstream.timeout`: one total deadline covering connect, send and read. 504 on timeout, 502 if the upstream fails.
- [x] `auth` (`api_key`):
  - 401 with a `WWW-Authenticate` challenge for a missing or invalid key
  - constant-time comparison
  - the key is never forwarded upstream
  - `auth.header` is validated when the config loads
- [x] `global_rate_limit` / `rate_limit`:
  - `fixed_window` and `sliding_window`, `per: ip` and `per: global`
  - each route gets its own limiter; `rate_limit: null` or an omitted `rate_limit` inherits the global limit
  - over the limit: 429 with `Retry-After`
  - `X-RateLimit-Limit` / `X-RateLimit-Remaining` on accepted responses
- [x] `upstream.targets` / `balance`:
  - `round_robin` (weights ignored; a startup warning is logged if weights other than 1 are set)
  - `weighted_round_robin` (smooth, nginx-style: 3:1 gives A A B A)
  - each route keeps its own rotation
  - requests rejected by auth or rate limiting don't take a turn
- [ ] `retry`, `circuit_breaker`, `request_transform`, `response_transform`, `health_check`: not implemented. Accepted and ignored, with a warning at startup.

Error responses are JSON: `{"error": "<code>", "message": "..."}`.

## Known limitations

- **Unhealthy load-balancing targets still get their turns,** because health checks and retry aren't implemented. Each of those requests fails:
  - an unreachable target returns **502**;
  - a target that accepts the connection but hangs returns **504** after the route's full timeout.

  The share of requests that fail matches the target's weight. With the supplied config, a dead `:3003` (weight 3 of 4) fails 75% of `/api/products` requests.
- **Slow clients:** the client socket timeout (60 s) applies to each read, not to the whole request. There is no cap on concurrent connections, so it doesn't protect against slow-client ("slowloris") attacks. Run behind a hardened edge proxy in production.
- **Per-IP limits use the socket address.** `X-Forwarded-For` is not trusted.
- **Response bodies are buffered, not streamed** (capped at 50 MiB). Request bodies are capped at 10 MiB.
- **On Windows, a dead `localhost` upstream takes about 4 s to return 502** (the OS retries refused connections). The delay is always limited by the route's timeout.

See [DECISIONS.md](DECISIONS.md) for priorities, architecture, trade-offs, review findings, and how AI tools were used.
