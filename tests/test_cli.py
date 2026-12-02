"""The real entry point: config from argv or env var, port from config, bad config exits."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.conftest import send

REPO = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def write_config(tmp_path: Path, port: int) -> Path:
    path = tmp_path / "cli.yaml"
    path.write_text(
        f"""
gateway:
  port: {port}
routes:
  - path: "/x"
    methods: ["GET"]
    upstream:
      url: "http://127.0.0.1:1"
""",
        encoding="utf-8",
    )
    return path


def wait_for_health(port: int, proc: subprocess.Popen, timeout: float = 10) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"gateway exited early: {proc.stderr.read().decode()}")
        try:
            return send(port, "GET", "/health", timeout=1).json()
        except OSError:
            time.sleep(0.1)
    pytest.fail("gateway did not become healthy")


@pytest.mark.parametrize("via", ["argv", "env"])
def test_starts_on_port_from_config(tmp_path, via):
    port = free_port()
    config = write_config(tmp_path, port)
    args = [sys.executable, "-m", "gatewaykit", "--host", "127.0.0.1"]
    env = dict(os.environ)
    if via == "argv":
        args.append(str(config))
    else:
        env["GATEWAYKIT_CONFIG"] = str(config)

    proc = subprocess.Popen(args, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert wait_for_health(port, proc)["status"] == "healthy"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_malformed_config_exits_with_clear_error(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text('routes:\n  - path: "/x"\n    methods: ["GET"]\n    upstream: {url: "nope"}\n', encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "gatewaykit", str(bad)], cwd=REPO, capture_output=True, timeout=30
    )
    assert proc.returncode == 2
    assert b"routes[0].upstream.url" in proc.stderr


def test_missing_config_argument_exits(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "GATEWAYKIT_CONFIG"}
    proc = subprocess.run(
        [sys.executable, "-m", "gatewaykit"], cwd=REPO, env=env, capture_output=True, timeout=30
    )
    assert proc.returncode != 0
    assert b"no config file given" in proc.stderr
