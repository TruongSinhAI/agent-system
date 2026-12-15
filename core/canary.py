"""Synthetic canary runner.

Runs 5 fixed, known-answer tasks (one per `task_type` in the registry) every
15 minutes, asserts each expected output exactly, and appends the outcome to
`canary/results.jsonl`.

CLI:
    sysctl canary run
    sysctl canary history --last 50

Alerts fire when any canary fails or when the p95 canary latency exceeds
2x its 7-day baseline.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

RESULTS_PATH = Path("canary/results.jsonl")
INTERVAL_SECONDS = 15 * 60
BASELINE_WINDOW_DAYS = 7
P95_MULTIPLIER = 2.0


# --------------------------------------------------------------------------
# Task registry
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CanaryTask:
    task_id: str
    task_type: str
    payload: dict
    expected: object
    tolerance: Optional[float] = None


def _echo(payload: dict) -> object:
    return payload["message"]


def _sum_numbers(payload: dict) -> object:
    return sum(payload["numbers"])


def _slugify(payload: dict) -> object:
    return "-".join(payload["text"].lower().split())


def _percentile(payload: dict) -> object:
    values = sorted(payload["values"])
    k = max(0, min(len(values) - 1, int(payload["index"])))
    return values[k]


def _json_roundtrip(payload: dict) -> object:
    return json.loads(json.dumps(payload["object"], sort_keys=True))


TASK_REGISTRY: Dict[str, Callable[[dict], object]] = {
    "echo": _echo,
    "aggregate": _sum_numbers,
    "transform": _slugify,
    "stats": _percentile,
    "serialize": _json_roundtrip,
}

CANARY_TASKS: List[CanaryTask] = [
    CanaryTask("echo-01", "echo", {"message": "canary-ok"}, "canary-ok"),
    CanaryTask("aggregate-01", "aggregate", {"numbers": [1, 2, 3, 4]}, 10),
    CanaryTask("transform-01", "transform", {"text": "Hello World"}, "hello-world"),
    CanaryTask("stats-01", "stats", {"values": [5, 1, 3, 2, 4], "index": 2}, 3),
    CanaryTask(
        "serialize-01",
        "serialize",
        {"object": {"b": 2, "a": 1}},
        {"a": 1, "b": 2},
    ),
]


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------

@dataclass
class CanaryResult:
    task_id: str
    task_type: str
    ok: bool
    latency_ms: float
    expected: object
    actual: object
    error: Optional[str] = None
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_json(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "task_id": self.task_id,
            "task_type": self.task_type,
            "ok": self.ok,
            "latency_ms": round(self.latency_ms, 3),
            "expected": self.expected,
            "actual": self.actual,
            "error": self.error,
        }


def run_task(task: CanaryTask) -> CanaryResult:
    handler = TASK_REGISTRY.get(task.task_type)
    start = time.perf_counter()
    if handler is None:
        return CanaryResult(
            task_id=task.task_id,
            task_type=task.task_type,
            ok=False,
            latency_ms=(time.perf_counter() - start) * 1000,
            expected=task.expected,
            actual=None,
            error=f"no handler for task_type {task.task_type!r}",
        )
    try:
        actual = handler(task.payload)
    except Exception as exc:  # noqa: BLE001 - canary must never raise
        return CanaryResult(
            task_id=task.task_id,
            task_type=task.task_type,
            ok=False,
            latency_ms=(time.perf_counter() - start) * 1000,
            expected=task.expected,
            actual=None,
            error=f"{type(exc).__name__}: {exc}",
        )
    latency = (time.perf_counter() - start) * 1000
    ok = actual == task.expected
    return CanaryResult(
        task_id=task.task_id,
        task_type=task.task_type,
        ok=ok,
        latency_ms=latency,
        expected=task.expected,
        actual=actual,
        error=None if ok else "output mismatch",
    )


def run_canary(tasks: Sequence[CanaryTask] = CANARY_TASKS) -> List[CanaryResult]:
    results = [run_task(t) for t in tasks]
    append_results(results)
    check_alerts(results)
    return results


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

def append_results(results: Iterable[CanaryResult], path: Path = RESULTS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for result in results:
            fh.write(json.dumps(result.to_json(), sort_keys=True) + "\n")


def read_results(path: Path = RESULTS_PATH) -> List[dict]:
    if not path.exists():
        return []
    rows: List[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def history(last: int = 50, path: Path = RESULTS_PATH) -> List[dict]:
    return read_results(path)[-last:]


# --------------------------------------------------------------------------
# Alerting
# --------------------------------------------------------------------------

def p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return ordered[idx]


def latency_baseline(path: Path = RESULTS_PATH) -> float:
    cutoff = datetime.now(timezone.utc) - timedelta(days=BASELINE_WINDOW_DAYS)
    latencies: List[float] = []
    for row in read_results(path):
        try:
            ts = datetime.fromisoformat(row["timestamp"])
        except (KeyError, ValueError):
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts >= cutoff:
            latencies.append(float(row.get("latency_ms", 0.0)))
    return p95(latencies)


def check_alerts(
    results: Sequence[CanaryResult], path: Path = RESULTS_PATH
) -> List[str]:
    alerts: List[str] = []
    for r in results:
        if not r.ok:
            alerts.append(
                f"canary failure: {r.task_id} ({r.task_type}) - {r.error}"
            )
    baseline = latency_baseline(path)
    current = p95([r.latency_ms for r in results])
    if baseline > 0 and current > P95_MULTIPLIER * baseline:
        alerts.append(
            f"canary p95 latency {current:.1f}ms exceeds "
            f"{P95_MULTIPLIER}x 7-day baseline {baseline