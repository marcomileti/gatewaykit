"""Same schema, different values: nothing may depend on the example config.

The config is written to a real YAML file and loaded through load_config, the
same path the CLI uses.
"""

import pytest

from gatewaykit.config import load_config
from tests.conftest import running_gateway, send

ALT_CONFIG = """
gateway:
  port: 9090
  global_timeout: "2s"
  global_rate_limit:
    requests: 1000
    window: "1m"
    strategy: "sliding_window"
    per: "global"

routes:
  - path: "/v1/accounts"
    methods: ["GET", "DELETE"]
    strip_prefix: false
    upstream:
      url: "{a}"

  - path: "/store/"
    methods: ["get"]
    strip_prefix: true
    upstream:
      targets:
        - url: "{b}"
          weight: 5
      balance: "round_robin"

  - path: "/reports"
    methods: ["GET"]
    upstream:
      url: "{a}/internal-reports"
      timeout: "250ms"
    retry:
      attempts: 2
      backoff: "fixed"
      initial_delay: "100ms"
      on: [503]
"""


@pytest.fixture(scope="module")
def alt(tmp_path_factory, upstream_a, upstream_b):
    path = tmp_path_factory.mktemp("alt") / "alt.yaml"
    path.write_text(ALT_CONFIG.format(a=upstream_a.url, b=upstream_b.url), encoding="utf-8")
    config = load_config(path)
    with running_gateway(config) as port:
        yield config, port


def test_values_come_from_the_file(alt):
    config, _ = alt
    assert config.port == 9090
    assert config.global_timeout == 2.0
    assert [r.path for r in config.routes] == ["/v1/accounts", "/store", "/reports"]


def test_example_routes_do_not_exist(alt):
    _, port = alt
    assert send(port, "GET", "/api/users").status == 404
    assert send(port, "GET", "/api/products/1").status == 404


def test_methods_from_config(alt):
    _, port = alt
    assert send(port, "DELETE", "/v1/accounts/5").json()["method"] == "DELETE"
    res = send(port, "POST", "/v1/accounts")
    assert res.status == 405
    assert res.headers["Allow"] == "DELETE, GET"


def test_strip_prefix_and_target_from_config(alt):
    _, port = alt
    echo = send(port, "GET", "/store/catalog/7").json()
    assert echo["upstream"] == "upstream-b"
    assert echo["path"] == "/catalog/7"


def test_base_path_and_route_timeout_from_config(alt):
    _, port = alt
    assert send(port, "GET", "/reports/q1").json()["path"] == "/internal-reports/reports/q1"
    assert send(port, "GET", "/reports/slow?delay=2").status == 504


def test_health_still_available(alt):
    _, port = alt
    assert send(port, "GET", "/health").json()["status"] == "healthy"
