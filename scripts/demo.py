"""Reproducible achlens demo over a real MCP stdio session.

Starts `achlens serve` as an MCP server, then plays the part of an AI assistant
handed a broken ACH file: generate a synthetic file with a known error, validate
it, explain the control totals, repair them, and validate again. The transcript
is written to docs/demo.md and embedded in the README.

    uv run python scripts/demo.py            # print the transcript
    uv run python scripts/demo.py --write    # update docs/demo.md and README.md
    uv run python scripts/demo.py --check    # fail if either is out of date (CI)

Everything is synthetic; no real account data is involved.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parents[1]
DEMO_DOC = ROOT / "docs" / "demo.md"
README = ROOT / "README.md"
START = "<!-- demo:start -->"
END = "<!-- demo:end -->"


async def _call(session: ClientSession, tool: str, arguments: dict[str, Any]) -> Any:
    result = await session.call_tool(tool, arguments)
    if result.is_error:
        raise RuntimeError(f"{tool} failed: {result.content}")
    return result.structured_content


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


async def run_demo() -> list[str]:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "achlens.cli", "serve"],
        cwd=str(ROOT),
    )
    lines: list[str] = []
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = sorted(tool.name for tool in (await session.list_tools()).tools)
            lines += [
                "**1. Connect.** An MCP client starts `achlens serve` over stdio and "
                f"sees {len(tools)} tools: " + ", ".join(f"`{t}`" for t in tools) + ".",
                "",
            ]

            generated = await _call(
                session,
                "generate_test_ach_file",
                {
                    "seed": 42,
                    "entries_per_batch": 3,
                    "effective_date": "261215",
                    "inject_errors": ["BC004"],
                },
            )
            broken = generated["content"]
            lines += [
                "**2. A broken file.** `generate_test_ach_file` builds a synthetic PPD "
                "file with one injected error (`BC004`: the batch's stated debit total "
                "is wrong).",
                "",
            ]

            report = await _call(session, "validate_ach_file", {"content": broken})
            findings = report.get("findings", [])
            lines += [
                "**3. Validate.** `validate_ach_file` reports "
                f"`valid: {str(report['valid']).lower()}` with "
                f"{len(findings)} finding(s):",
                "",
            ]
            for finding in findings:
                lines.append(
                    f"- `{finding['rule_id']}` {finding['severity']} on line "
                    f"{finding['line_number']}, field `{finding['field']}`: "
                    f"{finding['message']} Fix hint: {finding['fix_hint']}"
                )
            lines.append("")

            totals = await _call(session, "explain_control_totals", {"content": broken})
            mismatches = [
                comparison
                for batch in totals["batches"]
                for comparison in batch["comparisons"]
                if not comparison["matches"]
            ]
            lines += [
                "**4. Explain.** `explain_control_totals` recomputes every control "
                "field and shows exactly what disagrees:",
                "",
                "| Field | Stated | Recomputed | How it is computed |",
                "| --- | --- | --- | --- |",
            ]
            for comparison in mismatches:
                lines.append(
                    f"| `{comparison['field']}` | {_money(comparison['stated'])} | "
                    f"{_money(comparison['computed'])} | {comparison['explanation']} |"
                )
            lines.append("")

            repaired = await _call(
                session, "repair_control_records_tool", {"content": broken}
            )
            changes = repaired.get("changes", [])
            lines += [
                "**5. Repair.** `repair_control_records_tool` rewrites only derived "
                f"control fields ({len(changes)} change(s)); entry records are never "
                "touched:",
                "",
            ]
            for change in changes:
                lines.append(
                    f"- line {change['line']} `{change['field']}`: "
                    f"`{change['old']}` → `{change['new']}`"
                )
            lines.append("")

            fixed = await _call(
                session, "validate_ach_file", {"content": repaired["repaired_content"]}
            )
            lines += [
                "**6. Re-validate.** The repaired file is "
                f"`valid: {str(fixed['valid']).lower()}` with "
                f"{len(fixed.get('findings', []))} finding(s).",
            ]
    return lines


def render(lines: list[str]) -> str:
    return "\n".join(lines).rstrip() + "\n"


def demo_doc(body: str) -> str:
    return (
        "# achlens demo\n\n"
        "Generated by `scripts/demo.py`, which drives a real MCP stdio session "
        "against `achlens serve`. CI fails if this file drifts from the tools' "
        "actual output. All data is synthetic.\n\n" + body
    )


def readme_with(body: str) -> str:
    text = README.read_text(encoding="utf-8")
    if START not in text or END not in text:
        raise SystemExit("README.md is missing the demo markers")
    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    return f"{head}{START}\n{body}{END}{tail}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()

    body = render(asyncio.run(run_demo()))
    if args.write:
        DEMO_DOC.write_text(demo_doc(body), encoding="utf-8")
        README.write_text(readme_with(body), encoding="utf-8")
        print("updated docs/demo.md and README.md")
        return 0
    if args.check:
        stale = []
        if not DEMO_DOC.exists() or DEMO_DOC.read_text(encoding="utf-8") != demo_doc(
            body
        ):
            stale.append("docs/demo.md")
        if README.read_text(encoding="utf-8") != readme_with(body):
            stale.append("README.md")
        if stale:
            print("out of date: " + ", ".join(stale) + " (run scripts/demo.py --write)")
            return 1
        print("demo transcript is current")
        return 0
    print(body, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
