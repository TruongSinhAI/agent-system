"""system eval — golden-trace regression harness.

Commands
--------
system eval snapshot --last N
    Sample the N most recent *successful* task traces and write them into
    tests/regression/golden/ as fixtures of the form
    (input, expected_output_shape, expected_tool_sequence).

system eval run
    Replay every golden fixture and block merge / deploy if more than 2% of
    goldens regress on output shape or tool sequence. Prints a pass/fail
    summary plus the diff of any regressed fixture.

Wired into the pre-deploy hook (see .githooks/pre-deploy / Makefile `predeploy`).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

GOLDEN_DIR = Path("tests/regression/golden")
TRACE_STORE = Path(".system/traces")
REGRESSION_THRESHOLD = 0.02  # 2%


# --------------------------------------------------------------------------
# trace sampling
# --------------------------------------------------------------------------
@dataclass
class Trace:
    trace_id: str
    input: dict[str, Any]
    output: dict[str, Any]
    tool_sequence: list[str]
    ok: bool


def load_traces(limit: int | None = None) -> list[Trace]:
    traces: list[Trace] = []
    for path in sorted(TRACE_STORE.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        raw = json.loads(path.read_text())
        traces.append(
            Trace(
                trace_id=raw["trace_id"],
                input=raw["input"],
                output=raw["output"],
                tool_sequence=raw["tool_sequence"],
                ok=bool(raw.get("ok")),
            )
        )
        if limit is not None and len(traces) >= limit:
            break
    return traces


def output_shape(value: Any) -> Any:
    """Structural shape used for shape-equality comparison."""
    if isinstance(value, dict):
        return {k: output_shape(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [output_shape(value[0])] if value else []
    return type(value).__name__


def snapshot(last: int = 100) -> int:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    written = 0
    for trace in load_traces(last):
        if not trace.ok:
            continue
        fixture = {
            "trace_id": trace.trace_id,
            "input": trace.input,
            "expected_output_shape": output_shape(trace.output),
            "expected_tool_sequence": trace.tool_sequence,
        }
        (GOLDEN_DIR / f"{trace.trace_id}.json").write_text(json.dumps(fixture, indent=2, sort_keys=True))
        written += 1
    return written


# --------------------------------------------------------------------------
# replay
# --------------------------------------------------------------------------
@dataclass
class Regression:
    trace_id: str
    kind: str  # "output_shape" | "tool_sequence"
    expected: Any
    actual: Any

    def diff(self) -> str:
        return (
            f"  {self.trace_id} [{self.kind}]\n"
            f"    expected: {json.dumps(self.expected, sort_keys=True)}\n"
            f"    actual:   {json.dumps(self.actual, sort_keys=True)}"
        )


def replay() -> tuple[int, list[Regression]]:
    goldens = sorted(GOLDEN_DIR.glob("*.json"))
    regressions: list[Regression] = []
    for path in goldens:
        fixture = json.loads(path.read_text())
        result = run_task(fixture["input"])
        actual_shape = output_shape(result["output"])
        if actual_shape != fixture["expected_output_shape"]:
            regressions.append(
                Regression(fixture["trace_id"], "output_shape", fixture["expected_output_shape"], actual_shape)
            )
        if result["tool_sequence"] != fixture["expected_tool_sequence"]:
            regressions.append(
                Regression(fixture["trace_id"], "tool_sequence", fixture["expected_tool_sequence"], result["tool_sequence"])
            )
    return len(goldens), regressions


def run_task(task_input: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - agent hook
    raise NotImplementedError


# --------------------------------------------------------------------------
# entrypoints
# --------------------------------------------------------------------------
def cmd_snapshot(argv: Sequence[str]) -> int:
    last = 100
    if "--last" in argv:
        last = int(argv[argv.index("--last") + 1])
    written = snapshot(last)
    print(f"system eval snapshot: wrote {written} golden fixtures to {GOLDEN_DIR}")
    return 0


def cmd_run() -> int:
    total, regressions = replay()
    failed_ids = {r.trace_id for r in regressions}
    failed = len(failed_ids)
    rate = (failed / total) if total else 0.0

    print(f"system eval run: {total - failed}/{total} goldens passed ({rate:.2%} regressed)")
    for r in regressions:
        print(r.diff())

    if rate > REGRESSION_THRESHOLD:
        print(f"FAIL: {rate:.2%} of goldens regressed (threshold {REGRESSION_THRESHOLD:.0%})")
        return 1
    print("PASS")
    return 0


def predeploy() -> int:
    return cmd_run()


def main(argv: Sequence[str]) -> int:
    if not argv:
        print("usage: system eval {snapshot --last N | run}")
        return 2
    if argv[0] == "snapshot":
        return cmd_snapshot(argv[1:])
    if argv[0] == "run":
        return cmd_run()
    print(f"unknown subcommand: {argv[0]}")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))