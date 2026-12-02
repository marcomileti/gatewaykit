"""Entry point: ``python -m gatewaykit [CONFIG] [--port N]``.

The config path comes from the CLI argument or, if omitted, the
GATEWAYKIT_CONFIG environment variable.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from .config import ConfigError, load_config
from .gateway import Gateway
from .server import create_server

log = logging.getLogger("gatewaykit")

EXIT_CONFIG_ERROR = 2
EXIT_BIND_ERROR = 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gatewaykit", description="Config-driven API gateway")
    parser.add_argument(
        "config",
        nargs="?",
        default=os.environ.get("GATEWAYKIT_CONFIG"),
        help="path to the gateway YAML config (default: $GATEWAYKIT_CONFIG)",
    )
    parser.add_argument("--host", help="interface to bind (default: all interfaces, IPv6+IPv4)")
    parser.add_argument("--port", type=int, help="override gateway.port from the config")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if not args.config:
        parser.error("no config file given (pass a path or set GATEWAYKIT_CONFIG)")

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        log.error("invalid configuration: %s", exc)
        return EXIT_CONFIG_ERROR

    gateway = Gateway(config)
    port = args.port if args.port is not None else config.port
    try:
        server = create_server(gateway, args.host, port)
    except OSError as exc:
        log.error("cannot listen on %s:%d: %s", args.host or "*", port, exc)
        return EXIT_BIND_ERROR

    host, port = server.server_address[:2]
    log.info("GatewayKit listening on [%s]:%d with %d routes", host, port, len(config.routes))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
