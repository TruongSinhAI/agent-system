```python
#!/usr/bin/env python3
"""agent health — four-panel operational health report for the agent.

Usage:
    agent health [--window 7d] [--json]

Panels:
    1. throughput        tasks/day, 7-day trend, p50/p95 latency
    2. outcome quality   success rate, silent failures, human overrides
    3. knowledge cover   entries, entries touched last week, stale (>30d)
    4. risk register     top 5 tasks by volume with zero KB coverage

Exit code 1 if any panel breaches its threshold.
Wired into the scheduler as a daily digest.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

WINDOW_RE = re.compile(r"^(\d+)([dhw])$") if False else None  # placeholder, see below

import re  # noqa: E402  (kept after placeholder to avoid shadowing)

_WINDOW_UNITS = {"d": 1, "w": 7, "h": 1 / 24}

DEFAULT_WINDOW = "7d"
STALE_AFTER_DAYS = 30
RISK_TOP_N = 5

THRESHOLDS = {
    "min_tasks_per_day": 1.0,
    "min_success_rate": 0.85,
    "max_silent_failures": 3,
    "max_override_rate": 0.20,
    "min_knowledge_coverage": 0.60,
    "max_stale_ratio": 0.35,
    "max_uncovered_high_volume_tasks": 2,
}


def parse_window(spec: str) -> timedelta:
    m = re.match(r"^(\d+)([dhw])$", spec.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(
            f"invalid window {spec!r}; expected e.g. 7d, 2w, 48h"
        )
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(days=n * _WINDOW_UNITS[unit])


# --------------------------------------------------------------------------
# Data access (override in tests / real backends)
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    name: str
    started_at: datetime
    duration_s: float
    outcome: str  # "success" | "failure" | "silent_failure"
    overridden: bool = False
    kb_entries: Sequence[str] = field(default_factory=tuple)


@dataclass
class KnowledgeEntry:
    entry_id: str
    title: str
    last_touched: datetime
    touched_by: Sequence[str] = field(default_factory=tuple)


class Store:
    """Minimal in-memory store; swap for the real persistence layer."""

    def __init__(
        self,
        tasks: Optional[Iterable[TaskRecord]] = None,
        entries: Optional[Iterable[KnowledgeEntry]] = None,
    ) -> None:
        self.tasks: List[TaskRecord] = list(tasks or [])
        self.entries: List[KnowledgeEntry] = list(entries or [])

    def tasks_in(self, since: datetime, until: datetime) -> List[TaskRecord]:
        return [t for t in self.tasks if since <= t.started_at < until]

    def entries_touched_between(self, since: datetime, until: datetime) -> List[KnowledgeEntry]:
        return [e for e in self.entries if since <= e.last_touched < until]


# --------------------------------------------------------------------------
# Panel computation
# --------------------------------------------------------------------------

def _pct(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def panel_throughput(tasks: Sequence[TaskRecord], window: timedelta, now: datetime) -> Dict[str, Any]:
    days = max(window.total_seconds() / 86400.0, 1e-9)
    per_day = len(tasks) / days
    latencies = [t.duration_s for t in tasks]

    half = now - window / 2
    first = [t for t in tasks if t.started_at < half]
    second = [t for t in tasks if t.started_at >= half]
    first_rate = len(first) / (days / 2)
    second_rate = len(second) / (days / 2)
    trend = "flat"
    if first_rate > 0:
        delta = (second_rate - first_rate) / first_rate
        trend = "rising" if delta > 0.10 else "falling" if delta < -0.10 else "flat"

    return {
        "tasks_per_day": round(per_day, 2),
        "total_tasks": len(tasks),
        "trend": trend,
        "latency_p50_s": round(_pct(latencies, 0.50), 2),
        "latency_p95_s": round(_pct(latencies, 0.95), 2),
    }


def panel_outcomes(tasks: Sequence[TaskRecord]) -> Dict[str, Any]:
    n = len(tasks)
    successes = sum(1 for t in tasks if t.outcome == "success")
    silent = sum(1 for t in tasks if t.outcome == "silent_failure")
    overrides = sum(1 for t in tasks if t.overridden)
    return {
        "success_rate": round(successes / n, 4) if n else 0.0,
        "silent_failures": silent,
        "human_overrides": overrides,
        "override_rate": round(overrides / n, 4) if n else 0.0,
    }


def panel_knowledge(
    entries: Sequence[KnowledgeEntry],
    tasks: Sequence[TaskRecord],
    now: datetime,
) -> Dict[str, Any]:
    week_ago = now - timedelta(days=7)
    touched = [e for e in entries if e.last_touched >= week_ago]
    stale = [e for e in entries if (now - e.last_touched).days > STALE_AFTER_DAYS]
    covered = {eid for t in tasks for eid in t.kb_entries}
    covered_entries = [e for e in entries if e.entry_id in covered]
    total = len(entries)
    return {
        "entries": total,
        "entries_touched_last_week": len(touched),
        "stale_entries": len(stale),
        "coverage_ratio": round(len(covered_entries) / total, 4) if total else 0.0,
        "stale_ratio": round(len(stale) / total, 4) if total else 0.0,
    }


def panel_risk(tasks: Sequence[TaskRecord], top_n: int = RISK_TOP_N) -> Dict[str, Any]:
    by_name: Dict[str, Dict[str, Any]] = {}
    for t in tasks:
        rec = by_name.setdefault(t.name, {"task": t.name, "volume": 0, "kb_entries": set()})
        rec["volume"] += 1
        rec["kb_entries"].update(t.kb_entries)
    uncovered = [r for r in by_name.values() if not r["kb_entries"]]
    uncovered.sort(key=lambda r: r["volume"], reverse=True)
    top = uncovered[:top_n]
    return {
        "uncovered_tasks": len(uncovered),
        "top_uncovered": [
            {"task": r["task"], "volume": r["volume"]} for r in top
        ],
    }


# --------------------------------------------------------------------------
# Threshold evaluation
# --------------------------------------------------------------------------

def evaluate(panels: Dict[str, Any], thresholds: Dict[str, float]) -> List[str]:
    breaches: List[str] = []
    tp, oc, kn, rk = panels["throughput"], panels["outcomes"], panels["knowledge"], panels["risk"]

    if tp["tasks_per_day"] < thresholds["min_tasks_per_day"]:
        breaches.append(
            f"throughput: {tp['tasks_per_day']} tasks/day "
            f"< {thresholds['min_tasks_per_day']}"
        )
    if oc["success_rate"]