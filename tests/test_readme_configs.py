"""README client configurations must actually start the MCP server."""

import json
import re
from pathlib import Path

README = Path(__file__).resolve().parents[1] / "README.md"


def _json_blocks() -> list[object]:
    blocks = re.findall(r"```json\n(.*?)```", README.read_text(encoding="utf-8"), re.S)
    return [json.loads(block) for block in blocks]


def _launch_entries(node: object) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    if isinstance(node, dict):
        if node.get("command") == "uvx":
            found.append(node)
        for value in node.values():
            found.extend(_launch_entries(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_launch_entries(value))
    return found


def test_every_uvx_launch_config_runs_serve() -> None:
    entries = [entry for block in _json_blocks() for entry in _launch_entries(block)]
    assert entries, "expected at least one uvx client configuration in README"
    for entry in entries:
        # Bare `achlens` prints CLI help and exits, so the MCP client never connects.
        assert entry["args"] == ["achlens", "serve"], entry
