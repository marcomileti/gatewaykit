"""The mock upstream's dual-stack bind falls back to IPv4, like the gateway's default bind."""

import errno
import socket

import pytest

import mock_upstream
from mock_upstream import start_mock_upstream
from tests.conftest import send


def test_dual_stack_falls_back_to_ipv4_when_ipv6_is_missing(monkeypatch):
    monkeypatch.setattr(mock_upstream.socket, "has_ipv6", False)
    server = start_mock_upstream(host="::")
    try:
        assert server.address_family == socket.AF_INET
        assert send(server.port, "GET", "/healthz").status == 200
    finally:
        server.stop()


def test_dual_stack_falls_back_to_ipv4_when_ipv6_bind_fails(monkeypatch):
    real_server = mock_upstream.MockUpstreamServer

    def ipv6_unavailable(host, port, name=None):
        if host == "::":
            raise OSError(errno.EAFNOSUPPORT, "address family not supported")
        return real_server(host, port, name)

    monkeypatch.setattr(mock_upstream, "MockUpstreamServer", ipv6_unavailable)
    server = start_mock_upstream(host="::")
    try:
        assert server.address_family == socket.AF_INET
        assert send(server.port, "GET", "/healthz").status == 200
    finally:
        server.stop()


def test_port_in_use_is_reported_not_masked_by_fallback(monkeypatch):
    first = start_mock_upstream(host="::")
    if first.address_family != socket.AF_INET6:
        first.stop()
        pytest.skip("dual-stack bind unavailable on this host")

    attempted_hosts = []
    real_server = mock_upstream.MockUpstreamServer

    def recording(host, port, name=None):
        attempted_hosts.append(host)
        return real_server(host, port, name)

    monkeypatch.setattr(mock_upstream, "MockUpstreamServer", recording)
    try:
        with pytest.raises(OSError):
            start_mock_upstream(first.port, host="::")
    finally:
        first.stop()
    assert attempted_hosts == ["::"]  # no IPv4 retry for a busy port
