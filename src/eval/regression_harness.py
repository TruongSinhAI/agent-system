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

system eval golden --pin [--last N] [--k 20]
    Build the `GoldenSet`: cluster recent task signatures by embedding and
    pin the K (default 20) most-representative signatures — one medoid per
    cluster — into eval/golden_tasks.jsonl together with their expected tool
    sequence, output schema and baseline latency.

cli eval --golden
    Replay eval/golden_tasks.jsonl on every deploy in CI. Fails the build on
    any schema break, any unexpected tool, or any >40% latency regression, and
    appends the resulting `regression_rate` to the dashboard trend line.

Wired into the pre-deploy hook (see .githooks/pre-deploy / Makefile `predeploy`).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

GOLDEN_DIR = Path("tests/regression/golden")
TRACE_STORE = Path(".system/traces")
GOLDEN_TASKS = Path("eval/golden_tasks.jsonl")
TREND_LINE = Path("eval/trends/regression_rate.jsonl")
REGRESSION_THRESHOLD = 0.02  # 2%
GOLDEN_SET_SIZE = 20  # one pinned signature per cluster
LATENCY_REGRESSION_THRESHOLD = 0.40  # 40%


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
# GoldenSet — clustered, representative task signatures
# --------------------------------------------------------------------------
def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if not na or not nb:
        return 0.0
    return dot / (na * nb)


def _kmeans(vectors: list[list[float]], k: int, iters: int = 25) -> list[list[int]]:
    """Deterministic k-means (farthest-point init) returning cluster membership."""
    if not vectors:
        return []
    k = max(1, min(k, len(vectors)))
    centroids = [vectors[0]]
    while len(centroids) < k:
        best = max(
            range(len(vectors)),
            key=lambda i: min(_cosine(vectors[i], c) for c in centroids),
        )
        centroids.append(vectors[best])
    members: