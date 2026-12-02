# GatewayKit

A lightweight, config-driven API gateway written in Python. It uses only the standard library for HTTP, plus PyYAML to read the config. No proxy frameworks are used.

## Prerequisites

- Python 3.10 or newer (developed on 3.12)
- PyYAML and pytest (listed in `requirements.txt`)

## Setup

```bash
python -m venv .venv
# Windows:      .venv\Scripts\activate
# macOS/Linux:  source .venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
# Terminal 1: start mock upstreams on every port listed in the config
python mock_upstream.py --config gateway.yaml

# Terminal 2: start the gateway (it listens on gateway.port, 8080)
python -m gatewaykit gateway.yaml
# or: GATEWAYKIT_CONFIG=gateway.yaml python -m gatewaykit
# options: --port N (override the config's port), --host, --log-level

curl localhost:8080/health
curl localhost:8080/api/products/123      # forwarded to the upstream as /123
```

If the config is invalid, the gateway exits with code 2 and names the bad field. At startup it logs a warning for every config section it does not enforce yet.

## Tests

```bash
python -m pytest
```

The tests are self-contained: they start their own mock upstreams and gateways on free ports. The tests for the supplied config also need ports 3001–3006 to be free; if they aren't, those tests are skipped.

## Config feature checklist

- [x] `gateway.port`, config path from a command-line argument or `GATEWAYKIT_CONFIG`
- [x] `GET /health`
- [x] Routing (longest matching prefix), 404, 405 with an `Allow` header
- [x] `strip_prefix`
- [x] `global_timeout` and per-route `upstream.timeout` (504 on timeout, 502 if the upstream fails)
- [x] `auth` (`api_key`): 401 for a missing or invalid key, and the key is not forwarded upstream
- [x] `global_rate_limit` / `rate_limit`: `fixed_window` and `sliding_window`, `per: ip` and `per: global`. Over the limit returns 429 with `Retry-After`.
- [x] `upstream.targets` / `balance`: `round_robin` (weights ignored) and `weighted_round_robin` (smooth, nginx-style: 3:1 gives A A B A). Each route keeps its own rotation. Dead targets are not skipped, because `health_check` isn't implemented.
- [ ] `retry`, `circuit_breaker`, `request_transform`, `response_transform`, `health_check` (accepted and ignored, with a warning at startup)

See [DECISIONS.md](DECISIONS.md) for the reasoning behind each choice.
