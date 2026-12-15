"""Outcome recording and metrics reporting.

Adds an `Outcome` record that captures the signals a bare success/failure
flag hides: retries, latency, token spend, tool calls, human overrides, and
a cheap-judge self score. `status --metrics` surfaces them as p50/p95
latency, retry rate, override rate, and a self_score distribution next to
the plain success rate, and flags every task with retries > 0 or
overrides > 0 as a `near-miss`.
"""

from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Iterable, Optional


@dataclass
class Outcome:
    """Full result of one task execution.

    `ok` alone is uninformative: a task can return without raising and still
    have been slow, expensive, retried, or corrected by a human. Every field
    below is recorded so that "no exception" can be separated from "good".
    """

    task_id: str
    ok: bool
    retries: int = 0
    latency_ms: float = 0.0
    tokens_used: int = 0
    tool_calls: int = 0
    human_overrides: int = 0
    self_score: Optional[float] = None  # 0-1 from the cheap judge pass
    error: Optional[str] = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def near_miss(self) -> bool:
        """A task that only succeeded after intervention is not a clean win."""
        return self.retries > 0 or self.human_overrides > 0

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["near_miss"] = self.near_miss
        return d


def judge_self_score(
    task_id: str,
    output: Any,
    judge: Optional[Callable[[str, Any], float]] = None,
) -> Optional[float]:
    """Cheap judge pass: returns a 0-1 self score, or None if unavailable.

    The default judge is deliberately cheap (heuristic, no model call);
    callers may inject a stronger one.
    """
    if judge is not None:
        try:
            return max(0.0, min(1.0, float(judge(task_id, output))))
        except Exception:
            return None
    if output is None:
        return 0.0
    if isinstance(output, (list, tuple)) and not output:
        return 0.25
    return 0.75


def record_outcome(
    task_id: str,
    fn: Callable[[], Any],
    *,
    judge: Optional[Callable[[str, Any], float]] = None,
    max_retries: int = 0,
) -> Outcome:
    """Run `fn`, time it, retry it, judge it, and return the Outcome."""
    started = time.perf_counter()
    retries = 0
    output: Any = None
    error: Optional[str] = None
    ok = False

    while True:
        try:
            output = fn()
            ok = True
            break
        except Exception as exc:  # noqa: BLE001
            error = repr(exc)
            if retries >= max_retries:
                break
            retries += 1

    latency_ms = (time.perf_counter() - started) * 1000.0
    return Outcome(
        task_id=task_id,
        ok=ok,
        retries=retries,
        latency_ms=latency_ms,
        self_score=judge_self_score(task_id, output, judge) if ok else 0.0,
        error=error,
    )


def _percentile(values: Iterable[float], pct: float) -> float:
    vals = sorted(values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * pct
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return float(vals[lo] + (vals[hi] - vals[lo]) * (k - lo))


def compute_metrics(outcomes: Iterable[Outcome]) -> dict[str, Any]:
    rows = list(outcomes)
    n = len(rows)
    if n == 0:
        return {
            "tasks": 0,
            "success_rate": 0.0,
            "latency_p50_ms": 0.0,
            "latency_p95_ms": 0.0,
            "retry_rate": 0.0,
            "override_rate": 0.0,
            "near_miss_rate": 0.0,
            "self_score": {"p50": 0.0, "p95": 0.0, "mean": 0.0},
        }

    latencies = [r.latency_ms for r in rows]
    scores = [r.self_score for r in rows if r.self_score is not None]
    retries = sum(1 for r in rows if r.retries > 0)
    overrides = sum(1 for r in rows if r.human_overrides > 0)

    return {
        "tasks": n,
        "success_rate": sum(1 for r in rows if r.ok) / n,
        "latency_p50_ms": _percentile(latencies, 0.50),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "retry_rate": retries / n,
        "override_rate": overrides / n,
        "near_miss_rate": sum(1 for r in rows if r.near_miss) / n,
        "self_score": {
            "p50": _percentile(scores, 0.50),
            "p95": _percentile(scores, 0.95),
            "mean": statistics.fmean(scores) if scores else 0.0,
        },
    }


def status_metrics(outcomes: Iterable[Outcome]) -> str:
    """Render the `status --metrics` dashboard widget."""
    m = compute_metrics(outcomes)
    rows = [r for r in outcomes if r.near_miss]
    lines = [
        "status --metrics",
        f"  tasks            {m['tasks']}",
        f"  success_rate     {m['success_rate']:.1%}",
        f"  latency p50/p95  {m['latency_p50_ms']:.0f}ms / {m['latency_p95_ms']:.0f}ms",
        f"  retry_rate       {m['retry_rate']:.1%}",
        f"  override_rate    {m['override_rate']:.1%}",
        f"  self_score       p50 {m['self_score']['p50']:.2f} "
        f"p95 {m['self_score']['p95']:.2f} mean {m['self_score']['mean']:.2f}",
        f"  near-misses      {len(rows)} ({m['near_miss_rate']:.1%})",
    ]
    for r in rows:
        lines.append(
            f"    - {r.task_id}: retries={r.retries} overrides={r.human_overrides}"
        )
    return "\n".join(lines)


def dump_outcomes(path: str, outcomes: Iterable[Outcome]) -> None:
