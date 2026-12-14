"""Streamable HTTP transport for running one shared achlens instance.

stdio stays the default: the ACH file never leaves the user's machine. HTTP mode
is for an organization that wants a single instance inside its own network, so
it is locked down by default:

- path input, path-mode repair writes, and sensitive-value reveal are disabled
  (see ``ServerConfig.from_environment``)
- a bearer token is required whenever the server listens beyond loopback
- request bodies are capped relative to ``ACHLENS_MAX_BYTES``
- Host/Origin checks guard loopback servers against DNS rebinding
- sessions are stateless; nothing about a request is kept after it returns
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .config import TRANSPORT_ENV, ServerConfig

if TYPE_CHECKING:
    from mcp.server import MCPServer

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

TOKEN_ENV = "ACHLENS_HTTP_TOKEN"
MIN_TOKEN_LENGTH = 24
HEALTH_PATH = "/healthz"
# JSON-RPC framing plus string escaping can roughly double the file content.
BODY_OVERHEAD_BYTES = 64 * 1024


class HttpConfigError(ValueError):
    """Unsafe or invalid HTTP settings; the server refuses to start."""


def _split(value: str | None) -> tuple[str, ...]:
    return tuple(item.strip() for item in (value or "").split(",") if item.strip())


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class HttpSettings:
    host: str = "127.0.0.1"
    port: int = 8000
    path: str = "/mcp"
    token: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()

    @classmethod
    def from_environment(
        cls,
        *,
        host: str | None = None,
        port: int | None = None,
        path: str | None = None,
    ) -> HttpSettings:
        return cls(
            host=host or os.environ.get("ACHLENS_HTTP_HOST", "127.0.0.1"),
            port=port or int(os.environ.get("ACHLENS_HTTP_PORT", "8000")),
            path=path or os.environ.get("ACHLENS_HTTP_PATH", "/mcp"),
            token=os.environ.get(TOKEN_ENV) or None,
            allowed_hosts=_split(os.environ.get("ACHLENS_HTTP_ALLOWED_HOSTS")),
            allowed_origins=_split(os.environ.get("ACHLENS_HTTP_ALLOWED_ORIGINS")),
        )

    def validate(self) -> None:
        if not self.path.startswith("/") or self.path == HEALTH_PATH:
            raise HttpConfigError(
                f"HTTP path must start with / and not be {HEALTH_PATH}"
            )
        if not 0 < self.port < 65536:
            raise HttpConfigError("HTTP port must be between 1 and 65535")
        if self.token is not None and len(self.token) < MIN_TOKEN_LENGTH:
            raise HttpConfigError(
                f"{TOKEN_ENV} must be at least {MIN_TOKEN_LENGTH} characters"
            )
        if not is_loopback(self.host) and self.token is None:
            raise HttpConfigError(
                f"Refusing to listen on {self.host} without authentication. Set "
                f"{TOKEN_ENV} (for example: openssl rand -hex 32), or bind to "
                "127.0.0.1 for local use."
            )

    def transport_security(self) -> Any:
        from mcp.server.transport_security import TransportSecuritySettings

        hosts = list(self.allowed_hosts)
        origins = list(self.allowed_origins)
        if is_loopback(self.host):
            hosts += ["127.0.0.1:*", "localhost:*", "[::1]:*"]
            origins += ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        if not hosts:
            # Non-loopback with no explicit allowlist: the required bearer token
            # is the guard, since a rebinding page cannot know it.
            return TransportSecuritySettings(enable_dns_rebinding_protection=False)
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=origins,
        )


async def _send_json(
    send: Send, status: int, body: dict[str, Any], **headers: str
) -> None:
    payload = json.dumps(body).encode()
    raw_headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(payload)).encode()),
    ] + [(key.encode(), value.encode()) for key, value in headers.items()]
    await send(
        {"type": "http.response.start", "status": status, "headers": raw_headers}
    )
    await send({"type": "http.response.body", "body": payload})


class GatewayMiddleware:
    """Pure ASGI wrapper: health endpoint plus constant-time bearer auth.

    Written without BaseHTTPMiddleware so streamed responses pass through
    unbuffered, and lifespan events reach the MCP session manager untouched.
    """

    def __init__(self, app: ASGIApp, token: str | None) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode() if token else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == HEALTH_PATH:
            await _send_json(send, 200, {"status": "ok"})
            return
        if self.expected is not None:
            supplied = b""
            for name, value in scope.get("headers", []):
                if name == b"authorization":
                    supplied = value
                    break
            if not hmac.compare_digest(supplied, self.expected):
                await _send_json(
                    send,
                    401,
                    {
                        "error": "unauthorized",
                        "hint": "Send Authorization: Bearer <token>.",
                    },
                    **{"www-authenticate": "Bearer"},
                )
                return
        await self.app(scope, receive, send)


def build_app(server: MCPServer, settings: HttpSettings) -> ASGIApp:
    """Build the ASGI app; sets the transport so tool calls apply remote rules."""
    settings.validate()
    os.environ[TRANSPORT_ENV] = "streamable-http"
    config = ServerConfig.from_environment()
    inner = server.streamable_http_app(
        streamable_http_path=settings.path,
        stateless_http=True,
        max_request_body_size=config.max_bytes * 2 + BODY_OVERHEAD_BYTES,
        transport_security=settings.transport_security(),
        host=settings.host,
    )
    return GatewayMiddleware(inner, settings.token)


def serve_http(server: MCPServer, settings: HttpSettings) -> None:
    import uvicorn

    app = build_app(server, settings)
    level = ServerConfig.from_environment().log_level.lower()
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=level,
        access_log=level in {"debug", "info"},
        server_header=False,
    )


__all__ = [
    "GatewayMiddleware",
    "HttpConfigError",
    "HttpSettings",
    "build_app",
    "is_loopback",
    "serve_http",
]
