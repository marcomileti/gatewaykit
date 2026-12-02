"""Regression tests for request parsing hardening (independent review findings 1-3).

Raw sockets are used so malformed requests reach the gateway exactly as written;
http.client would refuse or rewrite many of them.
"""

import socket
import time

import pytest

from gatewaykit.server import BadRequest, normalize_path, parse_request_target
from mock_upstream import start_mock_upstream
from tests.conftest import running_gateway, send


def raw_status(port: int, payload: bytes, timeout: float = 5) -> str:
    """Send raw bytes; return the response status line. Fails (not hangs) on timeout."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(payload)
        data = b""
        while b"\r\n" not in data:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    return data.split(b"\r\n", 1)[0].decode()


def get(target: str) -> bytes:
    return f"GET {target} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode()


def post(headers: str, body: bytes = b"") -> bytes:
    return f"POST /open HTTP/1.1\r\nHost: x\r\n{headers}\r\n".encode() + body


@pytest.fixture(scope="module")
def upstreams():
    public, protected = start_mock_upstream(name="public"), start_mock_upstream(name="protected")
    yield public, protected
    public.stop()
    protected.stop()


@pytest.fixture(scope="module")
def gateway(upstreams):
    public, protected = upstreams
    config = {
        "routes": [
            {"path": "/", "methods": ["GET", "POST"], "upstream": {"url": public.url}},
            {"path": "/api", "methods": ["GET", "POST"], "upstream": {"url": public.url}},
            {"path": "/open", "methods": ["POST"], "upstream": {"url": public.url}},
            {
                "path": "/api/internal",
                "methods": ["GET", "POST"],
                "upstream": {"url": protected.url},
                "auth": {"type": "api_key", "header": "X-API-Key", "keys": ["secret"]},
            },
        ]
    }
    with running_gateway(config) as port:
        yield port


# --- 1. chunk sizes -------------------------------------------------------------------


@pytest.mark.parametrize("size", [b"-1", b"-5", b"+5", b"0x5", b"5_0", b" 5", b"", b"zz", b"1" * 17])
def test_malformed_chunk_sizes_rejected_quickly(gateway, size):
    started = time.monotonic()
    status = raw_status(gateway, post("Transfer-Encoding: chunked\r\n", size + b"\r\nhello\r\n0\r\n\r\n"))
    assert status.startswith("HTTP/1.1 400"), status
    # Before the fix, "-1" made rfile.read(-1) block until the client hung up, and
    # other negatives raised ValueError and dropped the connection without a response.
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("size_line", [b"5", b"5;ext=1", b"5 ", b"05"])
def test_valid_chunk_sizes_accepted(gateway, size_line):
    status = raw_status(gateway, post("Transfer-Encoding: chunked\r\nConnection: close\r\n", size_line + b"\r\nhello\r\n0\r\n\r\n"))
    assert status.startswith("HTTP/1.1 200"), status


def test_uppercase_hex_chunk_size(gateway):
    body = b"A\r\n0123456789\r\n0\r\n\r\n"
    assert raw_status(gateway, post("Transfer-Encoding: chunked\r\nConnection: close\r\n", body)).startswith("HTTP/1.1 200")


# --- 3. framing headers ---------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        "Content-Length: 3\r\nContent-Length: 3\r\n",  # duplicate, even when equal
        "Content-Length: 3\r\nContent-Length: 4\r\n",
        "Content-Length: +3\r\n",
        "Content-Length: 3,3\r\n",
        "Content-Length: 0x3\r\n",
        "Content-Length: 1_0\r\n",
        "Content-Length: -1\r\n",
        "Content-Length: \r\n",
        "Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n",
        "Transfer-Encoding: chunked\r\nContent-Length: 3\r\n",
    ],
)
def test_ambiguous_framing_rejected(gateway, upstreams, headers):
    public, _ = upstreams
    before = public.request_count
    status = raw_status(gateway, post(headers, b"abc"))
    assert status.startswith("HTTP/1.1 400"), status
    assert public.request_count == before


def test_unsupported_transfer_coding_rejected(gateway):
    assert raw_status(gateway, post("Transfer-Encoding: gzip, chunked\r\n")).startswith("HTTP/1.1 501")


def test_well_formed_content_length_still_works(gateway):
    status = raw_status(gateway, post("Content-Length: 3\r\nConnection: close\r\n", b"abc"))
    assert status.startswith("HTTP/1.1 200")


# --- 2. ambiguous paths cannot bypass route auth ------------------------------------------


@pytest.mark.parametrize(
    "target, expected",
    [
        ("/api/%69nternal", 401),  # encoded unreserved char: normalized, so auth applies
        ("/api/%69%6E%74%65%72%6E%61%6C/data", 401),
        ("http://evil.example/api/internal", 401),  # absolute-form reduced to its path
        ("/api//internal", 400),
        # http.server itself collapses *leading* slashes (CPython gh-87389) before we
        # see the path, so this arrives as /api/internal and auth applies.
        ("//api/internal", 401),
        ("/api/./internal", 400),
        ("/api/x/../internal", 400),
        ("/api/%2e%2e/api/internal", 400),
        ("/api%2Finternal", 400),
        ("/api%2finternal", 400),
        ("/api%5Cinternal", 400),
        ("/api\\internal", 400),
        ("/api/internal%00", 400),
        ("/api/%zz", 400),
        ("/api/%2", 400),
        ("*", 400),
    ],
)
def test_ambiguous_paths_cannot_reach_protected_upstream(gateway, upstreams, target, expected):
    public, protected = upstreams
    before_public, before_protected = public.request_count, protected.request_count
    status = raw_status(gateway, get(target))
    assert status.startswith(f"HTTP/1.1 {expected}"), status
    assert protected.request_count == before_protected
    assert public.request_count == before_public  # nor via a less specific open route


def test_normalized_path_is_what_gets_forwarded(gateway):
    echo = send(gateway, "GET", "/api/%7Euser/a%20b?x=%2F").json()
    assert echo["upstream"] == "public"
    assert echo["path"] == "/api/~user/a%20b"  # unreserved decoded, reserved kept encoded
    assert echo["query"] == "x=%2F"  # query string is never rewritten


def test_valid_key_still_reaches_protected_route_through_encoded_path(gateway):
    echo = send(gateway, "GET", "/api/%69nternal/x", headers={"X-API-Key": "secret"}).json()
    assert (echo["upstream"], echo["path"]) == ("protected", "/api/internal/x")


@pytest.mark.parametrize(
    "raw, normalized",
    [
        ("/", "/"),
        ("/a/b/", "/a/b/"),
        ("/%41%2d%5F%7e", "/A-_~"),
        ("/a%2bb", "/a%2Bb"),
        ("/caf%c3%a9", "/caf%C3%A9"),
    ],
)
def test_normalize_path(raw, normalized):
    assert normalize_path(raw) == normalized


def test_parse_request_target_does_not_treat_double_slash_as_host():
    # urlsplit("//api/internal") gives path "/internal"; our parser must not.
    with pytest.raises(BadRequest):
        parse_request_target("//api/internal")


def test_parse_request_target_keeps_query_raw():
    assert parse_request_target("/a/%62?q=%62#frag") == ("/a/b", "q=%62")


def test_parse_request_target_rejects_authority_form():
    with pytest.raises(BadRequest):
        parse_request_target("example.com:443")
