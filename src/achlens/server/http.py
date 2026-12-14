"""Streamable HTTP transport for running one shared achlens instance.

stdio stays the default: the ACH file never leaves the user's machine. HTTP mode
is for an organization that wants a single instance inside its own network, so
it is locked down by default:

- path input, path-mode repair writes, and sensitive-value reveal are disabled
  (see ``ServerConfig.from_environment``)
- a bearer token is required whenever the server listens beyond loopback;
  ACHLENS_HTTP_TOKENS gives each client its own revocable token
- per-client rate limits (429) and a concurrency cap (503) protect the CPU-bound
  validators, and GET /metrics (token required) reports usage without content
- request bodies are capped relative to ``ACHLENS_MAX_BYTES``
- Host/Origin checks guard loopback servers against DNS rebinding
- sessions are stateless; nothing about a request is kept after it returns
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import math
import os
import re
import time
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
TOKENS_ENV = "ACHLENS_HTTP_TOKENS"
MIN_TOKEN_LENGTH = 24
HEALTH_PATH = "/healthz"
METRICS_PATH = "/metrics"
# JSON-RPC framing plus string escaping can roughly double the file content.
BODY_OVERHEAD_BYTES = 64 * 1024
CLIENT_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")


class HttpConfigError(ValueError):
    """Unsafe or invalid HTTP settings; the server refuses to start."""


def _split(value: str | None) -> tuple[str, ...]:
    return tuple(item.strip() for item in (value or "").split(",") if item.strip())


def _int_env(name: str, default: int, minimum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as error:
        raise HttpConfigError(f"{name} must be an integer") from error
    if value < minimum:
        raise HttpConfigError(f"{name} must be at least {minimum}")
    return value


def parse_tokens(single: str | None, named: str | None) -> tuple[tuple[str, str], ...]:
    """Parse ACHLENS_HTTP_TOKEN (client "default") and ACHLENS_HTTP_TOKENS
    ("name:token,name:token") into (client, token) pairs."""
    pairs: list[tuple[str, str]] = []
    if single:
        pairs.append(("default", single))
    for item in _split(named):
        name, separator, token = item.partition(":")
        if not separator or not CLIENT_NAME.fullmatch(name):
            raise HttpConfigError(
                f"{TOKENS_ENV} entries must be name:token with a name of letters, "
                "digits, dot, dash or underscore"
            )
        pairs.append((name, token))
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise HttpConfigError("each HTTP token needs a distinct client name")
    if len({token for _, token in pairs}) != len(pairs):
        raise HttpConfigError("HTTP tokens must be distinct")
    return tuple(pairs)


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
    tokens: tuple[tuple[str, str], ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    max_concurrent: int = 8
    rate_per_minute: int = 120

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
            tokens=parse_tokens(
                os.environ.get(TOKEN_ENV) or None, os.environ.get(TOKENS_ENV)
            ),
            allowed_hosts=_split(os.environ.get("ACHLENS_HTTP_ALLOWED_HOSTS")),
            allowed_origins=_split(os.environ.get("ACHLENS_HTTP_ALLOWED_ORIGINS")),
            max_concurrent=_int_env("ACHLENS_HTTP_MAX_CONCURRENT", 8, 1),
            rate_per_minute=_int_env("ACHLENS_HTTP_RATE_LIMIT", 120, 0),
        )

    def validate(self) -> None:
        if not self.path.startswith("/") or self.path in {HEALTH_PATH, METRICS_PATH}:
            raise HttpConfigError(
                "HTTP path must start with / and not be "
                f"{HEALTH_PATH} or {METRICS_PATH}"
            )
        if not 0 < self.port < 65536:
            raise HttpConfigError("HTTP port must be between 1 and 65535")
        for name, token in self.tokens:
            if len(token) < MIN_TOKEN_LENGTH:
                raise HttpConfigError(
                    f"token for client {name} must be at least "
                    f"{MIN_TOKEN_LENGTH} characters"
                )
        if not is_loopback(self.host) and not self.tokens:
            raise HttpConfigError(
                f"Refusing to listen on {self.host} without authentication. Set "
                f"{TOKEN_ENV} or {TOKENS_ENV} (for example: openssl rand -hex 32), "
                "or bind to 127.0.0.1 for local use."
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


class Metrics:
    """Prometheus text-format counters. Labels are client names and status codes
    only; request content is never recorded."""

    def __init__(self) -> None:
        self.requests: dict[tuple[str, int], int] = {}
        self.rejected: dict[str, int] = {}
        self.duration_sum = 0.0
        self.duration_count = 0
        self.in_flight = 0

    def observe(self, client: str, status: int, seconds: float) -> None:
        key = (client, status)
        self.requests[key] = self.requests.get(key, 0) + 1
        self.duration_sum += seconds
        self.duration_count += 1

    def reject(self, reason: str) -> None:
        self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def render(self) -> str:
        lines = [
            "# HELP achlens_http_requests_total MCP HTTP requests by client, status.",
            "# TYPE achlens_http_requests_total counter",
        ]
        for (client, status), count in sorted(self.requests.items()):
            lines.append(
                f'achlens_http_requests_total{{client="{client}",status="{status}"}} '
                f"{count}"
            )
        lines += [
            "# HELP achlens_http_rejected_total Requests rejected before reaching MCP.",
            "# TYPE achlens_http_rejected_total counter",
        ]
        for reason, count in sorted(self.rejected.items()):
            lines.append(f'achlens_http_rejected_total{{reason="{reason}"}} {count}')
        lines += [
            "# HELP achlens_http_request_duration_seconds Time spent serving requests.",
            "# TYPE achlens_http_request_duration_seconds summary",
            f"achlens_http_request_duration_seconds_sum {self.duration_sum:.6f}",
            f"achlens_http_request_duration_seconds_count {self.duration_count}",
            "# HELP achlens_http_in_flight Requests currently being served.",
            "# TYPE achlens_http_in_flight gauge",
            f"achlens_http_in_flight {self.in_flight}",
        ]
        return "\n".join(lines) + "\n"


class _TokenBucket:
    def __init__(self, per_minute: int) -> None:
        self.capacity = float(per_minute)
        self.tokens = float(per_minute)
        self.refill_per_second = per_minute / 60.0
        self.updated = time.monotonic()

    def take(self) -> float:
        """Return 0 when allowed, otherwise seconds until a request is allowed."""
        now = time.monotonic()
        self.tokens = min(
            self.capacity, self.tokens + (now - self.updated) * self.refill_per_second
        )
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return 0.0
        return (1 - self.tokens) / self.refill_per_second


class GatewayMiddleware:
    """Pure ASGI wrapper: health, metrics, bearer auth, rate and concurrency limits.

    Written without BaseHTTPMiddleware so streamed responses pass through
    unbuffered, and lifespan events reach the MCP session manager untouched.
    """

    def __init__(
        self,
        app: ASGIApp,
        tokens: tuple[tuple[str, str], ...] = (),
        *,
        max_concurrent: int = 8,
        rate_per_minute: int = 120,
    ) -> None:
        self.app = app
        self.tokens = [(name, f"Bearer {token}".encode()) for name, token in tokens]
        self.max_concurrent = max_concurrent
        self.rate_per_minute = rate_per_minute
        self.buckets: dict[str, _TokenBucket] = {}
        self.metrics = Metrics()

    def _client(self, scope: Scope) -> str | None:
        if not self.tokens:
            return "local"
        supplied = b""
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                supplied = value
                break
        match = None
        # Compare against every token so timing does not reveal which one matched.
        for client, expected in self.tokens:
            if hmac.compare_digest(supplied, expected):
                match = client
        return match

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path")
        if path == HEALTH_PATH:
            await _send_json(send, 200, {"status": "ok"})
            return
        client = self._client(scope)
        if client is None:
            self.metrics.reject("unauthorized")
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
        if path == METRICS_PATH:
            body = self.metrics.render().encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/plain; version=0.0.4"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        if self.rate_per_minute > 0:
            bucket = self.buckets.setdefault(client, _TokenBucket(self.rate_per_minute))
            wait = bucket.take()
            if wait > 0:
                self.metrics.reject("rate_limited")
                await _send_json(
                    send,
                    429,
                    {"error": "rate_limited", "hint": "Slow down and retry."},
                    **{"retry-after": str(max(1, math.ceil(wait)))},
                )
                return
        if self.metrics.in_flight >= self.max_concurrent:
            self.metrics.reject("busy")
            await _send_json(
                send,
                503,
                {"error": "busy", "hint": "Server is at capacity; retry shortly."},
                **{"retry-after": "1"},
            )
            return

        status = 500
        started = time.monotonic()

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        self.metrics.in_flight += 1
        try:
            await self.app(scope, receive, capture)
        finally:
            self.metrics.in_flight -= 1
            self.metrics.observe(client, status, time.monotonic() - started)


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
    return GatewayMiddleware(
        inner,
        settings.tokens,
        max_concurrent=settings.max_concurrent,
        rate_per_minute=settings.rate_per_minute,
    )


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
