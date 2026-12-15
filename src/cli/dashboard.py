```python
#!/usr/bin/env python3
"""system dashboard — terminal widget for task, quality, knowledge and alert telemetry.

Panels
------
1. Throughput  : tasks/day sparkline for the last 14 days + success rate.
2. Quality     : p50/p90 quality-score trend for the top-5 task types.
3. Knowledge   : entry count, 7-day delta, top-5 most-hit entries,
                 top-5 task types by ``kb_miss``.
4. Alerts      : knowledge growth 0 for 7 consecutive days,
                 task-type p90 drift > 20%, auto_capture disabled.

Usage
-----
    system dashboard
    system dashboard --json
    system dashboard --watch 5
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

SPARKLINE_RAMP = " .:-=+*#%@"
SPARKLINE_DAYS = 14
TOP_N = 5
QUALITY_WINDOW_DAYS = 7
DRIFT_THRESHOLD = 0.20          # p90 drift > 20 %
STAGNATION_DAYS = 7             # zero knowledge growth for 7 consecutive days
DEFAULT_WATCH_SECONDS = 5
BAR_WIDTH = 28


# --------------------------------------------------------------------------- #
# data model
# --------------------------------------------------------------------------- #

@dataclass
class TaskRecord:
    day: date
    task_type: str
    ok: bool
    quality: float
    kb_miss: bool


@dataclass
class KnowledgeEntry:
    entry_id: str
    title: str
    hits: int
    created: date


@dataclass
class Snapshot:
    """Everything the dashboard needs, gathered in one shot."""
    today: date
    tasks: List[TaskRecord] = field(default_factory=list)
    knowledge: List[KnowledgeEntry] = field(default_factory=list)
    knowledge_history: Dict[date, int] = field(default_factory=dict)
    auto_capture: bool = True
    quality_baseline: Dict[str, float] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# data source (swap this out for the real store)
# --------------------------------------------------------------------------- #

def load_snapshot(today: Optional[date] = None) -> Snapshot:
    """Return the current snapshot.

    The real implementation reads the task ledger, the knowledge base index and
    the config file; the fallback below keeps the dashboard runnable standalone.
    """
    today = today or date.today()
    snap = Snapshot(today=today)

    try:  # pragma: no cover - optional dependency path
        from system.store import load_tasks, load_knowledge, load_config  # type: ignore

        snap.tasks = load_tasks(since=today - timedelta(days=SPARKLINE_DAYS))
        snap.knowledge = load_knowledge()
        snap.knowledge_history = load_knowledge_counts(
            since=today - timedelta(days=STAGNATION_DAYS)
        )
        snap.auto_capture = bool(load_config().get("auto_capture", True))
    except Exception:
        snap = _demo_snapshot(today)

    return snap


def _demo_snapshot(today: date) -> Snapshot:
    """Deterministic synthetic snapshot used when no store is available."""
    types = ["summarize", "refactor", "translate", "triage", "draft", "review"]
    tasks: List[TaskRecord] = []
    seed = 1234
    for offset in range(SPARKLINE_DAYS):
        day = today - timedelta(days=offset)
        for n in range(6, 22):
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            ok = (seed % 100) > 7
            seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
            tasks.append(
                TaskRecord(
                    day=day,
                    task_type=types[seed % len(types)],
                    ok=ok,
                    quality=40.0 + (seed % 55) + offset * 0.4,
                    kb_miss=(seed % 7 == 0),
                )
            )

    knowledge = [
        KnowledgeEntry(f"kb-{i:04d}", f"entry {i}", hits=(i * 37) % 211,
                       created=today - timedelta(days=30 - i))
        for i in range(40)
    ]
    history = {today - timedelta(days=d): 120 + d * 3 for d in range(STAGNATION_DAYS + 1)}
    return Snapshot(today=today, tasks=tasks, knowledge=knowledge,
                    knowledge_history=history, auto_capture=True)


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #

def sparkline(values: Sequence[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    out = []
    for v in values:
        idx = int((v - lo) / span * (len(SPARKLINE_RAMP) - 1))
        out.append(SPARKLINE_RAMP[idx])
    return "".join(out)


def daily_throughput(snap: Snapshot) -> List[Tuple[date, int, int]]:
    """(day, total, ok) for the last SPARKLINE_DAYS days, oldest first."""
    buckets: Dict[date, List[int]] = {}
    for t in snap.tasks:
        b = buckets.setdefault(t.day, [0, 0])
        b[0] += 1
        b[1] += 1 if t.ok else 0
    days = [snap.today - timedelta(days=i) for i in range(SPARKLINE_DAYS - 1, -1, -1)]
    return [(d, *buckets.get(d, [0, 0])) for d in days]


def success_rate(snap: Snapshot) -> float:
    if not snap.tasks:
        return 0.0
    return 100.0 * sum(1 for t in snap.tasks if t.ok) / len(snap.tasks)


def top_task_types(snap: Snapshot, n: int = TOP_N) -> List[str]:
    counts: Dict[str, int] = {}
    for t in snap.tasks:
        counts[t.task_type] = counts.get(t.task_type, 0) + 1
    return [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


def quality_trend(snap: Snapshot, task_type: str) -> Tuple[float, float]:
    """(p50, p90) quality score for a task type over QUALITY_WINDOW_DAYS."""
    cutoff = snap.today - timedelta(days=QUALITY_WINDOW_DAYS)
    scores = [t.quality for t in snap.tasks if t.task_type == task_type and t.day >= cutoff]
    if not scores:
        return 0.0, 0.0
    scores.sort()
    p50 = statistics.median(scores)
    idx = min(len(scores) - 1, int(round(0.90 * (len(scores) - 1))))
    return p50, scores[idx]


def knowledge_stats(snap: Snapshot) -> Dict[str, Any]:
    total = len(snap.knowledge)
    window = [snap.today - timedelta(days=i) for i in range(STAGNATION_DAYS, -1, -1)]
    series = [snap.knowledge_history.get(d, 0) for d in window]
    delta = (series[-1] - series[0]) if series else 0
    top_hits = sorted(snap.knowledge, key=lambda e: (-e.hits, e.entry_id))[:TOP_N]
    misses: Dict[str, int] = {}
    cutoff = snap.today - timedelta(days=QUALITY_WINDOW_DAYS)
    for t in snap.tasks:
        if t.kb_miss and t.day >= cutoff:
            misses[t.task_type] = misses.get(t.task_type, 0) + 1
    top_miss = sorted(misses.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]
    return {
        "entries": total,
        "delta_7d": delta,
        "series": series,
        "top_hits": [(e.entry_id, e.title, e.hits) for e in