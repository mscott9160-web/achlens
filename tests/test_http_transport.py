"""Streamable HTTP transport: settings, lockdown, auth, and a real client round trip."""

from __future__ import annotations

import asyncio
import http.client
import json
import socket
import threading
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

mcp = pytest.importorskip("mcp")
import httpx2  # noqa: E402
import uvicorn  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402
from typer.testing import CliRunner  # noqa: E402

from achlens.cli import app as cli_app  # noqa: E402
from achlens.server.app import mcp as server  # noqa: E402
from achlens.server.config import TRANSPORT_ENV, ServerConfig  # noqa: E402
from achlens.server.http import (  # noqa: E402
    HttpConfigError,
    HttpSettings,
    build_app,
)

TOKEN = "test-token-0123456789abcdefghijklmnop"


def test_refuses_to_listen_beyond_loopback_without_a_token() -> None:
    with pytest.raises(HttpConfigError, match="without authentication"):
        HttpSettings(host="0.0.0.0").validate()
    with pytest.raises(HttpConfigError, match="at least"):
        HttpSettings(host="0.0.0.0", tokens=(("default", "short"),)).validate()
    with pytest.raises(HttpConfigError, match="/metrics"):
        HttpSettings(path="/healthz").validate()
    HttpSettings(host="127.0.0.1").validate()
    HttpSettings(host="0.0.0.0", tokens=(("default", TOKEN),)).validate()


def test_remote_transport_forces_path_input_and_reveal_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ACHLENS_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("ACHLENS_ALLOW_REVEAL", "1")
    monkeypatch.setenv(TRANSPORT_ENV, "stdio")
    local = ServerConfig.from_environment()
    assert local.allowed_roots == (tmp_path.resolve(),)
    assert local.allow_reveal is True

    monkeypatch.setenv(TRANSPORT_ENV, "streamable-http")
    remote = ServerConfig.from_environment()
    assert remote.remote is True
    assert remote.allowed_roots == ()
    assert remote.allow_reveal is False


def test_cli_rejects_unsafe_http_bind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACHLENS_HTTP_TOKEN", raising=False)
    result = CliRunner().invoke(
        cli_app, ["serve", "--transport", "streamable-http", "--host", "0.0.0.0"]
    )
    assert result.exit_code == 2
    assert "without authentication" in result.output


@contextmanager
def running(settings: HttpSettings) -> Iterator[str]:
    app = build_app(server, settings)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    instance = uvicorn.Server(config)
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not instance.started:
        if time.monotonic() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.02)
    port = instance.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        instance.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def remote_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    # Even with an allowlisted root holding a real file, HTTP mode must refuse paths.
    monkeypatch.setenv(TRANSPORT_ENV, "stdio")
    monkeypatch.setenv("ACHLENS_ALLOWED_ROOTS", str(tmp_path))
    target = tmp_path / "server-side.ach"
    target.write_text("101 placeholder\n", encoding="utf-8")
    return target


class _LoopbackConnection(http.client.HTTPConnection):
    """Connects through socket.connect, which the suite's network guard allows
    for loopback, instead of socket.create_connection, which it blocks."""

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect((self.host, self.port))


def _request(
    url: str, body: bytes | None = None, headers: dict[str, str] | None = None
) -> tuple[int, str]:
    parsed = urllib.parse.urlsplit(url)
    connection = _LoopbackConnection(parsed.hostname or "127.0.0.1", parsed.port)
    headers = dict(headers or {})
    host = headers.pop("Host", None)
    connection.putrequest(
        "POST" if body is not None else "GET", parsed.path, skip_host=host is not None
    )
    if host is not None:
        connection.putheader("Host", host)
    for name, value in headers.items():
        connection.putheader(name, value)
    if body is not None:
        connection.putheader("Content-Length", str(len(body)))
    connection.endheaders(body)
    response = connection.getresponse()
    try:
        return response.status, response.read().decode()
    finally:
        connection.close()


MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


def test_health_is_open_and_mcp_requires_the_token(remote_env: Path) -> None:
    with running(HttpSettings(tokens=(("default", TOKEN),))) as base:
        assert _request(base + "/healthz") == (200, '{"status": "ok"}')
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()

        status, body = _request(base + "/mcp", ping, MCP_HEADERS)
        assert status == 401
        assert "unauthorized" in body

        wrong = {**MCP_HEADERS, "Authorization": "Bearer " + "x" * len(TOKEN)}
        assert _request(base + "/mcp", ping, wrong)[0] == 401


def test_authorized_client_round_trip_with_remote_lockdown(remote_env: Path) -> None:
    async def session_calls(base: str) -> dict[str, object]:
        headers = {"Authorization": f"Bearer {TOKEN}"}
        async with httpx2.AsyncClient(headers=headers, trust_env=False) as http:
            async with streamable_http_client(base + "/mcp", http_client=http) as (
                read,
                write,
                *_,
            ):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    status = await session.call_tool("server_status", {})
                    generated = await session.call_tool(
                        "generate_test_ach_file", {"seed": 7}
                    )
                    content = generated.structured_content["content"]
                    validated = await session.call_tool(
                        "validate_ach_file", {"content": content}
                    )
                    by_path = await session.call_tool(
                        "validate_ach_file", {"path": str(remote_env)}
                    )
                    return {
                        "tools": len(tools.tools),
                        "status": status.structured_content,
                        "valid": validated.structured_content["valid"],
                        "path_error": by_path.structured_content["error"]["code"],
                    }

    with running(HttpSettings(tokens=(("default", TOKEN),))) as base:
        result = asyncio.run(session_calls(base))

    assert result["tools"] == 10
    assert result["status"] == {
        "name": "achlens",
        "status": "ready",
        "transport": "streamable-http",
    }
    assert result["valid"] is True
    assert result["path_error"] == "PATH_NOT_ALLOWED"


def test_oversized_request_body_is_rejected(
    remote_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACHLENS_MAX_BYTES", "1000")
    with running(HttpSettings(tokens=(("default", TOKEN),))) as base:
        huge = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "validate_ach_file",
                    "arguments": {"content": "9" * 200_000},
                },
            }
        ).encode()
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        assert _request(base + "/mcp", huge, headers)[0] == 413


def test_loopback_server_rejects_rebinding_hosts(remote_env: Path) -> None:
    with running(HttpSettings()) as base:
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        status, _ = _request(
            base + "/mcp", ping, {**MCP_HEADERS, "Host": "attacker.example"}
        )
        assert status in {400, 403, 421}


OTHER = "other-client-token-0123456789abcdefgh"


def test_named_tokens_parse_and_reject_unsafe_specs() -> None:
    from achlens.server.http import parse_tokens

    assert parse_tokens(None, f"ci:{TOKEN}, laptop:{OTHER}") == (
        ("ci", TOKEN),
        ("laptop", OTHER),
    )
    assert parse_tokens(TOKEN, None) == (("default", TOKEN),)
    with pytest.raises(HttpConfigError, match="name:token"):
        parse_tokens(None, "no-separator")
    with pytest.raises(HttpConfigError, match="distinct client name"):
        parse_tokens(None, f"ci:{TOKEN},ci:{OTHER}")
    with pytest.raises(HttpConfigError, match="distinct"):
        parse_tokens(None, f"a:{TOKEN},b:{TOKEN}")


def _ping(base: str, token: str | None) -> int:
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
    headers = dict(MCP_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return _request(base + "/mcp", ping, headers)[0]


def test_each_named_client_authenticates_and_removed_tokens_stop_working(
    remote_env: Path,
) -> None:
    both = HttpSettings(tokens=(("ci", TOKEN), ("laptop", OTHER)))
    with running(both) as base:
        assert _ping(base, TOKEN) == 200
        assert _ping(base, OTHER) == 200
    # "Revoking" laptop = restarting without its entry.
    with running(HttpSettings(tokens=(("ci", TOKEN),))) as base:
        assert _ping(base, TOKEN) == 200
        assert _ping(base, OTHER) == 401


def test_per_client_rate_limit_returns_429_with_retry_after(remote_env: Path) -> None:
    settings = HttpSettings(
        tokens=(("ci", TOKEN), ("laptop", OTHER)), rate_per_minute=2
    )
    with running(settings) as base:
        assert [_ping(base, TOKEN) for _ in range(3)] == [200, 200, 429]
        # Another client has its own budget.
        assert _ping(base, OTHER) == 200


def test_concurrency_cap_returns_503_when_busy() -> None:
    from achlens.server.http import GatewayMiddleware

    release = asyncio.Event()

    async def slow_app(scope: object, receive: object, send: object) -> None:
        await release.wait()

    async def scenario() -> list[int]:
        middleware = GatewayMiddleware(slow_app, max_concurrent=1, rate_per_minute=0)
        statuses: list[int] = []

        async def capture(message: dict[str, object]) -> None:
            if message["type"] == "http.response.start":
                statuses.append(int(message["status"]))  # type: ignore[call-overload]

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b""}

        scope = {"type": "http", "path": "/mcp", "headers": []}
        first = asyncio.create_task(middleware(scope, receive, capture))
        await asyncio.sleep(0)
        try:
            # Must be rejected immediately while the first request is running.
            await asyncio.wait_for(middleware(scope, receive, capture), timeout=2)
        except TimeoutError:
            statuses.append(-1)  # admitted instead of rejected
        release.set()
        await first
        return statuses

    assert asyncio.run(scenario()) == [503]


def test_metrics_need_a_token_and_never_contain_file_content(remote_env: Path) -> None:
    with running(HttpSettings(tokens=(("ci", TOKEN),))) as base:
        call = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "validate_ach_file",
                    "arguments": {"content": "101 SECRET-ACH-CONTENT"},
                },
            }
        ).encode()
        headers = {**MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
        _request(base + "/mcp", call, headers)
        _ping(base, "wrong-token-0123456789abcdefghijkl")

        assert _request(base + "/metrics")[0] == 401
        status, body = _request(
            base + "/metrics", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    assert status == 200
    assert 'achlens_http_requests_total{client="ci",status="200"}' in body
    assert 'achlens_http_rejected_total{reason="unauthorized"}' in body
    assert "SECRET-ACH-CONTENT" not in body
    assert TOKEN not in body
