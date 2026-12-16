```python
#!/usr/bin/env python3
"""ai-system regress -- replay recorded traces against the current build.

Replays the last 20 SUCCESS traces (inputs only) from the trace store against
the current build inside a sandbox, comparing output schema and step count
against the recorded baseline. Prints a pass/fail table and exits non-zero on
any regression.

Baselines live in .regression/baselines/*.json.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

TRACE_STORE = Path(os.environ.get("AI_TRACE_STORE", ".traces"))
BASELINE_DIR = Path(".regression/baselines")
LIMIT = 20
SANDBOX_TIMEOUT = 120


# --------------------------------------------------------------------------
# Trace store
# --------------------------------------------------------------------------
def recent_success_traces(limit: int = LIMIT) -> List[Dict[str, Any]]:
    """Return the most recent SUCCESS traces, newest first."""
    if not TRACE_STORE.is_dir():
        return []
    traces: List[Dict[str, Any]] = []
    for path in sorted(TRACE_STORE.glob("*.json"), key=lambda p: p.name, reverse=True):
        try:
            record = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        if record.get("status") == "SUCCESS":
            traces.append(record)
        if len(traces) >= limit:
            break
    return traces


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------
def baseline_path(trace_id: str) -> Path:
    return BASELINE_DIR / f"{trace_id}.json"


def load_baseline(trace_id: str) -> Optional[Dict[str, Any]]:
    path = baseline_path(trace_id)
    if not path.is_file():
        return None
    return json.loads(path.read_text())


def save_baseline(trace_id: str, baseline: Dict[str, Any]) -> None:
    BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    baseline_path(trace_id).write_text(json.dumps(baseline, indent=2, sort_keys=True))


# --------------------------------------------------------------------------
# Sandbox replay
# --------------------------------------------------------------------------
def replay_in_sandbox(inputs: Dict[str, Any]) -> Dict[str, Any]:
    """Run the current build against `inputs` in an isolated sandbox."""
    with tempfile.TemporaryDirectory(prefix="ai-regress-") as sandbox:
        env = dict(os.environ, AI_SANDBOX=sandbox, AI_TRACE_STORE=os.devnull)
        proc = subprocess.run(
            [sys.executable, "-m", "agent.run", "--stdin"],
            input=json.dumps(inputs),
            capture_output=True,
            text=True,
            env=env,
            timeout=SANDBOX_TIMEOUT,
            cwd=sandbox,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip() or f"exit {proc.returncode}")
        return json.loads(proc.stdout)


def output_schema(result: Dict[str, Any]) -> Dict[str, str]:
    def walk(node: Any, prefix: str = "") -> Dict[str, str]:
        if isinstance(node, dict):
            out: Dict[str, str] = {}
            for key, value in node.items():
                out[f"{prefix}{key}"] = type(value).__name__
                out.update(walk(value, f"{prefix}{key}."))
            return out
        if isinstance(node, list) and node:
            return walk(node[0], f"{prefix}[].")
        return {}

    return walk(result.get("output", {}))


# --------------------------------------------------------------------------
# Comparison
# --------------------------------------------------------------------------
@dataclass
class Row:
    trace_id: str
    status: str
    detail: str


def compare(trace: Dict[str, Any], actual: Dict[str, Any]) -> Row:
    trace_id = trace["trace_id"]
    baseline = load_baseline(trace_id)
    if baseline is None:
        save_baseline(
            trace_id,
            {
                "trace_id": trace_id,
                "schema": output_schema(actual),
                "step_count": actual.get("step_count"),
            },
        )
        return Row(trace_id, "BASELINE", "recorded")

    schema_diff = sorted(
        set(baseline["schema"].items()) ^ set(output_schema(actual).items())
    )
    step_delta = actual.get("step_count") - baseline["step_count"]

    if schema_diff:
        return Row(trace_id, "FAIL", f"schema drift: {schema_diff[:3]}")
    if step_delta:
        return Row(trace_id, "FAIL", f"step_count {step_delta:+d}")
    return Row(trace_id, "PASS", "")


# --------------------------------------------------------------------------
# Command
# --------------------------------------------------------------------------
def cmd_regress(args: argparse.Namespace) -> int:
    traces = recent_success_traces(args.limit)
    if not traces:
        print("no SUCCESS traces found in trace store", file=sys.stderr)
        return 1

    rows: List[Row] = []
    for trace in traces:
        try:
            rows.append(compare(trace, replay_in_sandbox(trace["inputs"])))
        except Exception as exc:  # noqa: BLE001
            rows.append(Row(trace["trace_id"], "FAIL", f"error: {exc}"))

    width = max(len(r.trace_id) for r in rows) + 2
    print(f"{'TRACE'.ljust(width)}{'STATUS'.ljust(10)}DETAIL")
    for row in rows:
        print(f"{row.trace_id.ljust(width)}{row.status.ljust(10)}{row.detail}")

    failed = [r for r in rows if r.status == "FAIL"]
    print(f"\n{len(rows) - len(failed)}/{len(rows)} passed")
    return 1 if failed else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="ai-system regress")
    parser.add_argument("--limit", type=int, default=LIMIT)
    parser.add_argument("--update-baselines", action="store_true")
    args = parser.parse_args(argv)
    if args.update_baselines:
        BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    return cmd_regress(args)


if __name__ == "__main__":
    raise SystemExit(main())
```