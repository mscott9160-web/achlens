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
        HttpSettings(host="0.0.0.0", token="short").validate()
    with pytest.raises(HttpConfigError, match="/healthz"):
        HttpSettings(path="/healthz").validate()
    HttpSettings(host="127.0.0.1").validate()
    HttpSettings(host="0.0.0.0", token=TOKEN).validate()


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
    with running(HttpSettings(token=TOKEN)) as base:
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

    with running(HttpSettings(token=TOKEN)) as base:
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
    with running(HttpSettings(token=TOKEN)) as base:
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
