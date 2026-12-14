"""Environment-backed server configuration."""

import os
from dataclasses import dataclass
from pathlib import Path


def _integer(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if parsed <= 0:
        raise ValueError(f"{name} must be positive")
    return parsed


TRANSPORT_ENV = "ACHLENS_TRANSPORT"
REMOTE_TRANSPORTS = frozenset({"streamable-http"})


@dataclass(frozen=True)
class ServerConfig:
    allowed_roots: tuple[Path, ...] = ()
    allow_reveal: bool = False
    max_bytes: int = 5_000_000
    max_findings: int = 200
    log_level: str = "WARNING"
    transport: str = "stdio"

    @property
    def remote(self) -> bool:
        """True when clients reach the server over the network."""
        return self.transport in REMOTE_TRANSPORTS

    @classmethod
    def from_environment(cls) -> "ServerConfig":
        transport = os.environ.get(TRANSPORT_ENV, "stdio").strip() or "stdio"
        remote = transport in REMOTE_TRANSPORTS
        raw_roots = os.environ.get("ACHLENS_ALLOWED_ROOTS", "")
        # Over the network a "path" names a file on the server, not the caller's
        # machine, so path input (and path-mode repair writes) stay off and
        # sensitive values are never revealed, whatever the environment says.
        roots = (
            ()
            if remote
            else tuple(
                Path(value).expanduser().resolve()
                for value in raw_roots.split(os.pathsep)
                if value.strip()
            )
        )
        return cls(
            allowed_roots=roots,
            allow_reveal=not remote
            and os.environ.get("ACHLENS_ALLOW_REVEAL", "0") == "1",
            max_bytes=_integer("ACHLENS_MAX_BYTES", 5_000_000),
            max_findings=_integer("ACHLENS_MAX_FINDINGS", 200),
            log_level=os.environ.get("ACHLENS_LOG_LEVEL", "WARNING").upper(),
            transport=transport,
        )


__all__ = ["REMOTE_TRANSPORTS", "TRANSPORT_ENV", "ServerConfig"]
