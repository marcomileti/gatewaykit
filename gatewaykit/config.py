"""Load and validate gateway.yaml into typed, immutable config objects.

All validation happens once, at startup. A malformed config fails fast with the
exact location of the problem (e.g. ``routes[1].upstream.timeout``) instead of
failing on the first request that happens to touch the bad field.

Sections that the schema defines but this gateway does not enforce yet are
still accepted, so any valid config loads. They are kept on the route as raw
data and reported at startup (see ``gateway.build_route_handler``).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import yaml

log = logging.getLogger(__name__)

HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
RATE_LIMIT_STRATEGIES = frozenset({"fixed_window", "sliding_window"})
RATE_LIMIT_KEYS = frozenset({"ip", "global"})
BALANCE_STRATEGIES = frozenset({"round_robin", "weighted_round_robin"})
AUTH_TYPES = frozenset({"api_key"})

DEFAULT_PORT = 8080
DEFAULT_TIMEOUT_SECONDS = 30.0

# Route sections defined by the schema that are accepted but not enforced yet.
UNSUPPORTED_ROUTE_SECTIONS = (
    "retry",
    "circuit_breaker",
    "request_transform",
    "response_transform",
    "health_check",
)
_ROUTE_KEYS = frozenset(
    {"path", "methods", "strip_prefix", "upstream", "rate_limit", "auth", *UNSUPPORTED_ROUTE_SECTIONS}
)
_GATEWAY_KEYS = frozenset({"port", "global_timeout", "global_rate_limit"})


class ConfigError(ValueError):
    """The config file is missing, unreadable, or does not follow the schema."""


# --------------------------------------------------------------------------- #
# Config objects
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RateLimitConfig:
    requests: int
    window: float  # seconds
    strategy: str  # "fixed_window" | "sliding_window"
    per: str  # "ip" | "global"


@dataclass(frozen=True)
class Target:
    url: str
    scheme: str
    host: str
    port: int
    base_path: str  # path component of the upstream URL, without trailing "/"
    weight: int = 1

    @property
    def netloc(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass(frozen=True)
class UpstreamConfig:
    targets: tuple[Target, ...]
    balance: str
    timeout: float | None  # None -> use the gateway's global_timeout


@dataclass(frozen=True)
class AuthConfig:
    type: str
    header: str
    keys: frozenset[str]


@dataclass(frozen=True)
class RouteConfig:
    path: str
    methods: frozenset[str]
    strip_prefix: bool
    upstream: UpstreamConfig
    rate_limit: RateLimitConfig | None  # None -> fall back to global_rate_limit
    auth: AuthConfig | None
    unsupported: Mapping[str, Any]  # raw sections we accept but do not enforce


@dataclass(frozen=True)
class GatewayConfig:
    port: int
    global_timeout: float
    global_rate_limit: RateLimitConfig | None
    routes: tuple[RouteConfig, ...]

    def timeout_for(self, route: RouteConfig) -> float:
        return route.upstream.timeout if route.upstream.timeout is not None else self.global_timeout

    def rate_limit_for(self, route: RouteConfig) -> RateLimitConfig | None:
        return route.rate_limit if route.rate_limit is not None else self.global_rate_limit


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def load_config(path: str | Path) -> GatewayConfig:
    """Read and validate a YAML config file. Raises ConfigError on any problem."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {str(path)!r}: {exc.strerror or exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {str(path)!r}: {exc}") from exc
    return parse_config(data)


def parse_config(data: Any) -> GatewayConfig:
    """Validate an already-parsed YAML document."""
    root = _mapping(data, "config")
    _warn_unknown_keys(root, {"gateway", "routes"}, "config")

    gw = _mapping(root.get("gateway", {}), "gateway")
    _warn_unknown_keys(gw, _GATEWAY_KEYS, "gateway")
    port = _int(gw.get("port", DEFAULT_PORT), "gateway.port", minimum=0)
    if port > 65535:
        raise ConfigError(f"gateway.port: {port} is not a valid TCP port")
    global_timeout = (
        parse_duration(gw["global_timeout"], "gateway.global_timeout")
        if "global_timeout" in gw
        else DEFAULT_TIMEOUT_SECONDS
    )
    global_rate_limit = (
        _rate_limit(gw["global_rate_limit"], "gateway.global_rate_limit")
        if gw.get("global_rate_limit") is not None
        else None
    )

    raw_routes = root.get("routes")
    if not isinstance(raw_routes, list) or not raw_routes:
        raise ConfigError("routes: must be a non-empty list")
    routes = tuple(_route(r, f"routes[{i}]") for i, r in enumerate(raw_routes))

    seen: dict[str, int] = {}
    for i, route in enumerate(routes):
        if route.path in seen:
            raise ConfigError(f"routes[{i}].path: duplicate of routes[{seen[route.path]}] ({route.path!r})")
        seen[route.path] = i

    return GatewayConfig(
        port=port,
        global_timeout=global_timeout,
        global_rate_limit=global_rate_limit,
        routes=routes,
    )


# RFC 9110 §5.1: a field name is a "token" (letters, digits and !#$%&'*+-.^_`|~).
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)\s*$")
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


def parse_duration(value: Any, where: str) -> float:
    """'500ms' | '30s' | '1m' | '1h' | bare number of seconds -> float seconds (> 0)."""
    if isinstance(value, bool):
        raise ConfigError(f"{where}: invalid duration {value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        match = _DURATION_RE.match(value)
        if not match:
            raise ConfigError(f"{where}: invalid duration {value!r} (expected e.g. '500ms', '30s', '1m')")
        seconds = float(match.group(1)) * _UNIT_SECONDS[match.group(2)]
    else:
        raise ConfigError(f"{where}: invalid duration {value!r}")
    if seconds <= 0:
        raise ConfigError(f"{where}: duration must be greater than zero")
    return seconds


# --------------------------------------------------------------------------- #
# Section parsers
# --------------------------------------------------------------------------- #


def _route(data: Any, where: str) -> RouteConfig:
    raw = _mapping(data, where)
    _warn_unknown_keys(raw, _ROUTE_KEYS, where)

    path = _str(raw.get("path"), f"{where}.path")
    if not path.startswith("/"):
        raise ConfigError(f"{where}.path: must start with '/' (got {path!r})")
    if len(path) > 1:
        path = path.rstrip("/")
    # Request paths are normalized before routing (see server.normalize_path), so
    # a route path must already be in normal form or it could never match.
    segments = path.split("/")[1:]
    if "%" in path or "\\" in path or (len(path) > 1 and "" in segments) or any(s in (".", "..") for s in segments):
        raise ConfigError(
            f"{where}.path: must be a plain path without '%', '\\', '//' or dot segments (got {path!r})"
        )

    methods_raw = raw.get("methods")
    if not isinstance(methods_raw, list) or not methods_raw:
        raise ConfigError(f"{where}.methods: must be a non-empty list of HTTP methods")
    methods = set()
    for j, m in enumerate(methods_raw):
        method = _str(m, f"{where}.methods[{j}]").upper()
        if method not in HTTP_METHODS:
            raise ConfigError(f"{where}.methods[{j}]: unsupported HTTP method {m!r}")
        methods.add(method)

    strip_prefix = raw.get("strip_prefix", False)
    if not isinstance(strip_prefix, bool):
        raise ConfigError(f"{where}.strip_prefix: must be true or false")

    rate_limit = raw.get("rate_limit")
    auth = raw.get("auth")
    unsupported = {}
    for section in UNSUPPORTED_ROUTE_SECTIONS:
        if raw.get(section) is not None:
            unsupported[section] = _mapping(raw[section], f"{where}.{section}")

    return RouteConfig(
        path=path,
        methods=frozenset(methods),
        strip_prefix=strip_prefix,
        upstream=_upstream(raw.get("upstream"), f"{where}.upstream"),
        rate_limit=_rate_limit(rate_limit, f"{where}.rate_limit") if rate_limit is not None else None,
        auth=_auth(auth, f"{where}.auth") if auth is not None else None,
        unsupported=unsupported,
    )


def _upstream(data: Any, where: str) -> UpstreamConfig:
    raw = _mapping(data, where)
    _warn_unknown_keys(raw, {"url", "targets", "balance", "timeout"}, where)
    has_url, has_targets = "url" in raw, "targets" in raw
    if has_url == has_targets:
        raise ConfigError(f"{where}: specify exactly one of 'url' or 'targets'")

    if has_url:
        targets = (_target(raw["url"], 1, f"{where}.url"),)
    else:
        raw_targets = raw["targets"]
        if not isinstance(raw_targets, list) or not raw_targets:
            raise ConfigError(f"{where}.targets: must be a non-empty list")
        parsed = []
        for i, t in enumerate(raw_targets):
            t_where = f"{where}.targets[{i}]"
            t_raw = _mapping(t, t_where)
            weight = _int(t_raw.get("weight", 1), f"{t_where}.weight", minimum=1)
            parsed.append(_target(t_raw.get("url"), weight, f"{t_where}.url"))
        targets = tuple(parsed)

    balance = raw.get("balance", "round_robin")
    if balance not in BALANCE_STRATEGIES:
        raise ConfigError(f"{where}.balance: must be one of {sorted(BALANCE_STRATEGIES)} (got {balance!r})")

    timeout = parse_duration(raw["timeout"], f"{where}.timeout") if "timeout" in raw else None
    return UpstreamConfig(targets=targets, balance=balance, timeout=timeout)


def _target(url: Any, weight: int, where: str) -> Target:
    url = _str(url, where)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"{where}: must be an absolute http(s) URL (got {url!r})")
    if parts.query or parts.fragment:
        raise ConfigError(f"{where}: must not contain a query string or fragment (got {url!r})")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise ConfigError(f"{where}: invalid port in {url!r}") from exc
    return Target(
        url=url,
        scheme=parts.scheme,
        host=parts.hostname,
        port=port,
        base_path=parts.path.rstrip("/"),
        weight=weight,
    )


def _rate_limit(data: Any, where: str) -> RateLimitConfig:
    raw = _mapping(data, where)
    _warn_unknown_keys(raw, {"requests", "window", "strategy", "per"}, where)
    if "window" not in raw:
        raise ConfigError(f"{where}.window: required")
    strategy = raw.get("strategy", "fixed_window")
    if strategy not in RATE_LIMIT_STRATEGIES:
        raise ConfigError(f"{where}.strategy: must be one of {sorted(RATE_LIMIT_STRATEGIES)} (got {strategy!r})")
    per = raw.get("per", "ip")
    if per not in RATE_LIMIT_KEYS:
        raise ConfigError(f"{where}.per: must be one of {sorted(RATE_LIMIT_KEYS)} (got {per!r})")
    return RateLimitConfig(
        requests=_int(raw.get("requests"), f"{where}.requests", minimum=1),
        window=parse_duration(raw["window"], f"{where}.window"),
        strategy=strategy,
        per=per,
    )


def _auth(data: Any, where: str) -> AuthConfig:
    raw = _mapping(data, where)
    _warn_unknown_keys(raw, {"type", "header", "keys"}, where)
    auth_type = raw.get("type")
    if auth_type not in AUTH_TYPES:
        raise ConfigError(f"{where}.type: must be one of {sorted(AUTH_TYPES)} (got {auth_type!r})")
    header = _str(raw.get("header"), f"{where}.header")
    if not _HEADER_NAME.fullmatch(header):
        raise ConfigError(f"{where}.header: {header!r} is not a valid HTTP header name")
    keys = raw.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ConfigError(f"{where}.keys: must be a non-empty list")
    return AuthConfig(
        type=auth_type,
        header=header,
        keys=frozenset(_str(k, f"{where}.keys[{i}]") for i, k in enumerate(keys)),
    )


# --------------------------------------------------------------------------- #
# Primitive validators
# --------------------------------------------------------------------------- #


def _mapping(value: Any, where: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: must be a mapping (got {type(value).__name__})")
    return value


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}: must be a non-empty string (got {value!r})")
    return value


def _int(value: Any, where: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: must be an integer (got {value!r})")
    if value < minimum:
        raise ConfigError(f"{where}: must be >= {minimum} (got {value})")
    return value


def _warn_unknown_keys(raw: Mapping[str, Any], known: frozenset[str] | set[str], where: str) -> None:
    for key in raw:
        if key not in known:
            log.warning("%s: unknown key %r ignored", where, key)
