#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Compare two saved MCP tools/list responses for tool-contract regressions.

MCP clients typically save the raw tools/list JSON-RPC response returned by a
server. This script converts two saved responses into ToolScope's
toolscope.schema/v1 format and runs the offline commands against them:

  scripts/compare-tool-baselines.mjs   structural diff between tool definitions
  scripts/probe-tool-baselines.mjs     replay supplied calls and results, with
                                       --require-coverage to flag changed
                                       schema directions missing an example

The responses below are synthetic. Between captures, read_temperature drops "F"
from its unit enum and adds "stale" to its result status enum, while
list_stations is unchanged.

Run from a source checkout after installing the root dependencies:

    INSPECTOR_SKIP_CLIENT_INSTALL=1 npm ci
    python3 examples/mcp_tools_list_regression.py

Exits 0 when both expected regressions are witnessed and 1 otherwise.
Converted files are written to a temporary directory and removed on exit.
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = "Synthetic station server"

BEFORE = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
        "tools": [
            {
                "name": "read_temperature",
                "description": "Read the synthetic station temperature",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "station": {"type": "string"},
                        "unit": {"type": "string", "enum": ["C", "F"]},
                    },
                    "required": ["station"],
                    "additionalProperties": False,
                },
                "outputSchema": {
                    "type": "object",
                    "properties": {
                        "value": {"type": "number"},
                        "unit": {"type": "string", "enum": ["C", "F"]},
                        "status": {"type": "string", "enum": ["ok"]},
                    },
                    "required": ["value", "unit", "status"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "list_stations",
                "description": "List the synthetic stations",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]
    },
}

AFTER = json.loads(json.dumps(BEFORE))
_temperature = AFTER["result"]["tools"][0]
_temperature["inputSchema"]["properties"]["unit"]["enum"] = ["C"]
_temperature["outputSchema"]["properties"]["status"]["enum"] = ["ok", "stale"]

PROBES = {
    "format": "toolscope.probes/v1",
    "cases": [
        {
            "id": "celsius-call-control",
            "tool": "read_temperature",
            "direction": "input",
            "value": {"station": "north", "unit": "C"},
        },
        {
            "id": "fahrenheit-call-removed",
            "tool": "read_temperature",
            "direction": "input",
            "value": {"station": "north", "unit": "F"},
        },
        {
            "id": "ok-result-control",
            "tool": "read_temperature",
            "direction": "output",
            "value": {"value": 21.5, "unit": "C", "status": "ok"},
        },
        {
            "id": "stale-result-added",
            "tool": "read_temperature",
            "direction": "output",
            "value": {"value": 21.5, "unit": "C", "status": "stale"},
        },
    ],
}


def to_baseline(response, captured_at):
    """Convert a tools/list response into a toolscope.schema/v1 baseline export."""
    tools = response["result"]["tools"]
    return {
        "format": "toolscope.schema/v1",
        "server": SERVER,
        "capturedAt": captured_at,
        "definitions": {
            tool["name"]: json.dumps(tool, sort_keys=True, separators=(",", ":"))
            for tool in tools
        },
    }


def run_node(script, *args):
    proc = subprocess.run(
        ["node", str(ROOT / "scripts" / script), *map(str, args)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    report = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc.returncode, report, proc.stderr.strip()


def main():
    if shutil.which("node") is None:
        print("Node.js is required to run the ToolScope scripts.")
        return 1
    if not (ROOT / "node_modules").is_dir():
        print("Install the root dependencies first: INSPECTOR_SKIP_CLIENT_INSTALL=1 npm ci")
        return 1

    problems = []
    with tempfile.TemporaryDirectory(prefix="toolscope-mcp-") as tmp:
        work = Path(tmp)
        before = work / "before.json"
        after = work / "after.json"
        probes = work / "probes.json"
        before.write_text(json.dumps(to_baseline(BEFORE, "2026-12-01T00:00:00.000Z")))
        after.write_text(json.dumps(to_baseline(AFTER, "2026-12-20T00:00:00.000Z")))
        probes.write_text(json.dumps(PROBES))

        names = [tool["name"] for tool in BEFORE["result"]["tools"]]
        print(f"converted 2 tools/list responses for {SERVER}: {', '.join(names)}")

        code, report, err = run_node("compare-tool-baselines.mjs", before, after)
        print(f"compare exit {code}")
        if report is None:
            print(err)
            return 1
        for change in report["changes"]:
            fields = ", ".join(change["fields"]) or "none"
            paths = ", ".join(d["path"] for d in change.get("details", [])) or "none"
            print(f"  {change['name']}: {change['kind']}, fields {fields}, paths {paths}")
        if code != 1 or [c["name"] for c in report["changes"]] != ["read_temperature"]:
            problems.append("structural comparison did not report only read_temperature")

        code, report, err = run_node(
            "probe-tool-baselines.mjs", "--require-coverage", before, after, probes
        )
        print(f"probe --require-coverage exit {code}")
        if report is None:
            print(err)
            return 1
        for case in report["cases"]:
            print(
                f"  {case['id']}: {case['direction']} "
                f"{case['before']['status']} -> {case['after']['status']}, {case['verdict']}"
            )
        coverage = report.get("coverage", {})
        uncovered = ", ".join(
            f"{u['tool']} {u['direction']}" for u in coverage.get("uncovered", [])
        ) or "none"
        print(
            f"  regressions {report['regressions']}, coverage "
            f"{coverage.get('covered')} of {coverage.get('changed')} changed directions, "
            f"uncovered {uncovered}"
        )
        print(f"  compatibilityProven: {json.dumps(report['compatibilityProven'])}")
        verdicts = [case["verdict"] for case in report["cases"]]
        expected = [
            "accepted-example",
            "input-regression",
            "accepted-example",
            "output-regression",
        ]
        if code != 1 or verdicts != expected or report["regressions"] != 2:
            problems.append("probe check did not witness the two expected regressions")
        if coverage.get("uncovered") != []:
            problems.append("a changed schema direction was left without an example")

    if problems:
        for problem in problems:
            print(f"FAIL: {problem}")
        return 1
    print("PASS: one input regression and one output regression witnessed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
