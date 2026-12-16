"""Task calibration: difficulty tiering, success tracking, and reporting.

Adds:
  * 4 difficulty tiers (trivial / simple / complex / novel) assigned by a
    heuristic over tool-call count, step count, retries, and task_type novelty.
  * Per-task tier recording.
  * Daily `calibration_report` with success rate bucketed by difficulty tier,
    by task_type, and by duration percentile (p50 / p95 / p99).
  * Dashboard widget `SuccessRateByDifficulty` (stacked bar, 7-day rolling).
  * `--calibration` flag on the existing status command.
  * Alerting when any tier drops below 95% even if the aggregate is 100%.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Difficulty tiers
# --------------------------------------------------------------------------


class Difficulty(str, Enum):
    TRIVIAL = "trivial"
    SIMPLE = "simple"
    COMPLEX = "complex"
    NOVEL = "novel"


DIFFICULTY_ORDER: Sequence[Difficulty] = (
    Difficulty.TRIVIAL,
    Difficulty.SIMPLE,
    Difficulty.COMPLEX,
    Difficulty.NOVEL,
)

# Heuristic thresholds.
TRIVIAL_MAX_TOOL_CALLS = 1
TRIVIAL_MAX_STEPS = 2
SIMPLE_MAX_TOOL_CALLS = 5
SIMPLE_MAX_STEPS = 10
COMPLEX_MAX_TOOL_CALLS = 20
COMPLEX_MAX_STEPS = 40

TIER_SUCCESS_THRESHOLD = 0.95
ROLLING_WINDOW_DAYS = 7

#: task_type values known to the heuristic; anything else is treated as novel.
KNOWN_TASK_TYPES = frozenset(
    {
        "edit_file",
        "run_tests",
        "refactor",
        "search",
        "summarize",
        "generate",
    }
)


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    success: bool
    duration_s: float
    tool_calls: int = 0
    steps: int = 0
    retries: int = 0
    difficulty: Optional[Difficulty] = None
    day: date = field(default_factory=date.today)

    def __post_init__(self) -> None:
        if self.difficulty is None:
            self.difficulty = assign_difficulty(self)


def assign_difficulty(record: TaskRecord) -> Difficulty:
    """Heuristic tier assignment.

    Order of evaluation matters: novelty wins outright, then retries, then
    tool-call / step volume.
    """
    if record.task_type not in KNOWN_TASK_TYPES:
        return Difficulty.NOVEL
    if record.retries > 0:
        return Difficulty.COMPLEX if record.steps > SIMPLE_MAX_STEPS else Difficulty.SIMPLE
    if record.tool_calls <= TRIVIAL_MAX_TOOL_CALLS and record.steps <= TRIVIAL_MAX_STEPS:
        return Difficulty.TRIVIAL
    if record.tool_calls <= SIMPLE_MAX_TOOL_CALLS and record.steps <= SIMPLE_MAX_STEPS:
        return Difficulty.SIMPLE
    if record.tool_calls <= COMPLEX_MAX_TOOL_CALLS and record.steps <= COMPLEX_MAX_STEPS:
        return Difficulty.COMPLEX
    return Difficulty.NOVEL


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def _rate(successes: int, total: int) -> Optional[float]:
    return (successes / total) if total else None


def success_rate_by_difficulty(records: Iterable[TaskRecord]) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[Difficulty, Dict[str, int]] = defaultdict(lambda: {"ok": 0, "n": 0})
    for r in records:
        b = buckets[r.difficulty]
        b["n"] += 1
        b["ok"] += int(r.success)
    out: Dict[str, Dict[str, Any]] = {}
    for tier in DIFFICULTY_ORDER:
        b = buckets.get(tier, {"ok": 0, "n": 0})
        out[tier.value] = {
            "total": b["n"],
            "successes": b["ok"],
            "success_rate": _rate(b["ok"], b["n"]),
        }
    return out


def success_rate_by_task_type(records: Iterable[TaskRecord]) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, Dict[str, int]] = defaultdict(lambda: {"ok": 0, "n": 0})
    for r in records:
        b = buckets[r.task_type]
        b["n"] += 1
        b["ok"] += int(r.success)
    return {
        tt: {
            "total": b["n"],
            "successes": b["ok"],
            "success_rate": _rate(b["ok"], b["n"]),
        }
        for tt, b in sorted(buckets.items())
    }


def duration_percentiles(records: Iterable[TaskRecord]) -> Dict[str, Optional[float]]:
    durations = sorted(r.duration_s for r in records)
    if not durations:
        return {"p50": None, "p95": None, "p99": None}

    def pct(q: float) -> float:
        if len(durations) == 1:
            return durations[0]
        pos = q * (len(durations) - 1)
        lo = int(pos)
        hi = min(lo + 1, len(durations) - 1)
        frac = pos - lo
        return durations[lo] * (1 - frac) + durations[hi] * frac

    return {"p50": pct(0.50), "p95": pct(0.95), "p99": pct(0.99)}


def aggregate_success_rate(records: Iterable[TaskRecord]) -> Optional[float]:
    recs = list(records)
    return _rate(sum(int(r.success) for r in recs), len(recs))


def check_tier_alerts(by_difficulty: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Alert on any tier below the threshold, regardless of aggregate health."""
    alerts = []
    for tier in DIFFICULTY_ORDER:
        entry = by_difficulty[tier.value]
        rate = entry["success_rate"]
        if rate is not None and rate < TIER_SUCCESS_THRESHOLD:
            alerts.append(
                {
                    "tier": tier.value,
                    "success_rate": rate,
                    "threshold": TIER_SUCCESS_THRESHOLD,
                    "total": entry["total"],
                    "message": (
                        f"tier '{tier.value}' success rate {rate:.1%} "
                        f"< {TIER_SUCCESS_THRESHOLD:.0%}"
                    ),
                }
            )
    return alerts


def build_calibration_report(records: Sequence[TaskRecord], day: date) -> Dict[str, Any]:
    by_diff = success_rate_by_difficulty(records)
    return {
        "report": "calibration_report",
        "day": day.isoformat(),
        "tasks": len(records),
        "aggregate_success_rate": aggregate_success_rate(records),
        "by_difficulty": by_diff,
        "by_task_type": success_rate_by_task_type(records),
        "duration_percentiles_s": duration_percentiles(records),
        "alerts": check_tier_alerts(by_diff),
    }


# --------------------------------------------------------------------------
# Dashboard widget
# --------------------------------------------------------------------------


def success_rate_by_difficulty_widget(
    records: Sequence[TaskRecord], as_of: date
) -> Dict[str, Any]:
    """Stacked bar, 7-day rolling window."""
    start = as_of - timedelta(days=ROLLING_WINDOW_DAYS - 1)
    window = [r for r in records if start <= r.day <= as_of]
    days = [(start + timedelta(days=i)).isoformat() for i in range(ROLLING_WINDOW_DAYS)]

    series: Dict[str, List[Optional[float]]] = {t.value: [] for t in DIFFICULTY_ORDER}
    for d in days:
        day_recs = [r for r in window if r.day.isoformat() == d]
        by_diff = success_rate_by_difficulty(day_recs)
        for tier in DIFFICULTY_ORDER:
            series[tier.value].append(by_diff[tier.value]["success_rate"])

    return {
