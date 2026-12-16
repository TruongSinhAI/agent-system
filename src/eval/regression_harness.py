system eval — golden-trace regression harness.

Commands
--------
system eval snapshot --last N
    Sample the N most recent *successful* task traces (default 30) and write
    them into evals/golden/*.json as fixtures of the form
    (input, expected_output_shape, expected_tool_sequence).

system eval run
    Replay every fixture in evals/golden/ against the current prompt/config
    and diff the result. Fails the build on *any* regressed golden task.

system eval run --on-change
    Same replay, but gated: wired into .githooks/pre-commit so that any edit
    to a prompt or rule file must pass the golden set before the commit lands.

system eval golden --pin [--last N] [--k 20]
    Build the `GoldenSet`: cluster recent task signatures by embedding and
    pin the K (default 20) most-representative signatures — one medoid per
    cluster — into eval/golden_tasks.jsonl together with their expected tool
    sequence, output schema and baseline latency.

cli eval --golden
    Replay eval/golden_tasks.jsonl on every deploy in CI. Fails the build on
    any schema break, any unexpected tool, or any >40% latency regression, and
    appends the resulting `regression_rate` to the dashboard trend line.

python -m src.eval.regression_harness --limit 50 --from-traces
    Golden-task regression harness. Samples the N (default 50) most recent
    *successful* historical tasks, re-runs each one against the current
    prompt/rules, and diffs the result against the stored reference using
    three checks:

      1. task completed (no crash, no unresolved error),
      2. tool-call sequence length matches within +/-1,
      3. semantic similarity of the output is above 0.85.

    Writes reports/regression_<date>.json and exits non-zero when the pass
    rate drops below 95%.

    --chaos
        Inject simulated failures (timeout, tool error, empty response) into
        10% of the runs to verify that the error paths still degrade cleanly
        instead of crashing. Chaos runs are scored on error-path handling,
        not on output similarity.

Wired into the pre-deploy hook (see .githooks/pre-deploy / Makefile `predeploy`)
and, for `--on-change`, into .githooks/pre-commit.

"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

GOLDEN_DIR = Path("evals/golden")
TRACE_STORE = Path(".system/traces")
GOLDEN_TASKS = Path("eval/golden_tasks.jsonl")
TREND_LINE = Path("eval/trends/regression_rate.jsonl")
REGRESSION_THRESHOLD = 0.02  # 2%
GOLDEN_SET_SIZE = 20  # one pinned signature per cluster
LATENCY_REGRESSION_THRESHOLD = 0.40  # 40%

# --- golden-task regression harness ---------------------------------------
REPORT_DIR = Path("reports")
DEFAULT_LIMIT = 50
PASS_RATE_THRESHOLD = 0.95  # 95%
SEMANTIC_SIMILARITY_THRESHOLD = 0.85
TOOL_SEQUENCE_TOLERANCE = 1  # +/-1 tool call
CHAOS_RATE = 0.10  # 10% of runs get a simulated failure
CHAOS_FAILURES = ("timeout", "tool_error", "empty_response")

# --- snapshot / replay suite ----------------------------------------------
SNAPSHOT_DEFAULT_N = 30  # last 30 successful tasks
SNAPSHOT_GLOB = "*.json"
PROMPT_GLOBS = ("prompts/**/*.md", "prompts/**/*.yaml", "rules/**/*.yaml")
PRE_COMMIT_HOOK = Path(".githooks/pre-commit")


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
        if not raw.get("ok", False):
            continue
        traces.append(
            Trace(
                trace_id=raw["trace_id"],
                input=raw.get("input", {}),
                output=raw.get("output", {}),
                tool_sequence=list(raw.get("tool_sequence", [])),
                ok=True,
            )
        )
        if limit is not None and len(traces) >= limit:
            break
    return traces


# --------------------------------------------------------------------------
# snapshot: last N successful tasks -> evals/golden/*.json
# --------------------------------------------------------------------------
def output_shape(value: Any) -> Any:
    """Reduce an output payload to a comparable structural shape."""
    if isinstance(value, dict):
        return {k: output_shape(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [output_shape(value[0])] if value else []
    return type(value).__name__


def snapshot_goldens(last: int = SNAPSHOT_DEFAULT_N) -> list[Path]:
    """Write the N most recent successful traces into evals/golden/*.json."""
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for trace in load_traces(limit=last):
        fixture = {
            "trace_id": trace.trace_id,
            "input": trace.input,
            "expected_output_shape": output_shape(trace.output),
            "expected_tool_sequence": trace.tool_sequence,
            "snapshotted_at": datetime.now(timezone.utc).isoformat(),
        }
        path = GOLDEN_DIR / f"{trace.trace_id}.json"
        path.write_text(json.dumps(fixture, indent=2, sort_keys=True) + "\n")
        written.append(path)
    return written


def load_golden_fixtures() -> list[dict[str, Any]]:
    fixtures: list[dict[str, Any]] = []
    for path in sorted(GOLDEN_DIR.glob(SNAPSHOT_GLOB)):
        fixtures.append(json.loads(path.read_text()))
    return fixtures


# --------------------------------------------------------------------------
# replay + diff
# --------------------------------------------------------------------------
@dataclass
class GoldenResult:
    trace_id: str
    passed: bool
    diffs: list[str] = field(default_factory=list)


def replay(fixture: dict[str, Any]) -> dict[str, Any]:
    """Run one golden task against the current prompt/config."""
    return subprocess.run(
        [sys.executable, "-m", "src.eval.replay_one", "--trace", fixture["trace_id"]],
        capture_output=True,
        text=True,
        check=False,
    ).stdout and json.loads(
        subprocess.run(
            [sys.executable, "-m", "src.eval.replay_one", "--trace", fixture["trace_id"]],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    )


def diff_fixture(fixture: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    diffs: list[str] = []
    if output_shape(actual.get("output")) != fixture["expected_output_shape"]:
        diffs.append("output_shape mismatch")
    expected_tools = list(fixture["expected_tool_sequence"])
    actual_tools = list(actual.get("tool_sequence", []))
    if abs(len(actual_tools