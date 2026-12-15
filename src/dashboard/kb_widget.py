```python
"""kb_report — knowledge-base health dashboard widget + weekly markdown export.

Provides:
  * compute_report()          -> Report dataclass (all metrics below)
  * render_dashboard()        -> terminal/panel widget text
  * render_weekly_markdown()  -> weekly markdown export
  * queue_distill_run()       -> queues a distill run for a coverage gap
  * CLI: kb-report [--generate-for <cluster>] [--json] [--markdown] [--out PATH]

Metrics exposed:
  total_entries, delta_7d, delta_30d, top_entries (10), reuse_rate,
  avg_confidence, stale_entries, coverage_gaps.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

STALE_AFTER_DAYS = 30
TOP_N = 10
DELTA_WINDOWS = (7, 30)
QUEUE_FILE = Path(os.environ.get("KB_DISTILL_QUEUE", ".kb/distill_queue.jsonl"))

# --------------------------------------------------------------------------
# Data access (override these to plug into the real store)
# --------------------------------------------------------------------------


@dataclass
class KBEntry:
    entry_id: str
    intent_cluster: str
    use_count: int = 0
    confidence: float = 0.0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_used_at: datetime | None = None


@dataclass
class Task:
    task_id: str
    created_at: datetime
    kb_entries_consulted: Sequence[str] = ()


def load_entries() -> list[KBEntry]:  # pragma: no cover - adapter
    """Return all KB entries. Replace with the real store adapter."""
    return []


def load_tasks(since: datetime) -> list[Task]:  # pragma: no cover - adapter
    """Return tasks created at/after `since`. Replace with real adapter."""
    return []


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


@dataclass
class Gap:
    intent_cluster: str
    task_count: int
    last_seen: datetime | None = None


@dataclass
class Report:
    generated_at: datetime
    total_entries: int
    delta_7d: int
    delta_30d: int
    top_entries: list[tuple[str, int]]
    reuse_rate: float
    tasks_consulting_kb: int
    tasks_total: int
    avg_confidence: float
    stale_entries: int
    coverage_gaps: list[Gap]


def _delta(entries: Iterable[KBEntry], days: int, now: datetime) -> int:
    cutoff = now - timedelta(days=days)
    return sum(1 for e in entries if e.created_at >= cutoff)


def compute_report(
    entries: Sequence[KBEntry] | None = None,
    tasks: Sequence[Task] | None = None,
    now: datetime | None = None,
) -> Report:
    now = now or datetime.now(timezone.utc)
    entries = list(entries) if entries is not None else load_entries()
    tasks = list(tasks) if tasks is not None else load_tasks(now - timedelta(days=30))

    total = len(entries)
    deltas = {d: _delta(entries, d, now) for d in DELTA_WINDOWS}

    top = sorted(entries, key=lambda e: (-e.use_count, e.entry_id))[:TOP_N]
    top_entries = [(e.entry_id, e.use_count) for e in top]

    consulted = [t for t in tasks if t.kb_entries_consulted]
    tasks_total = len(tasks)
    reuse_rate = (len(consulted) / tasks_total) if tasks_total else 0.0

    confidences = [e.confidence for e in entries]
    avg_confidence = statistics.fmean(confidences) if confidences else 0.0

    stale_cutoff = now - timedelta(days=STALE_AFTER_DAYS)
    stale_entries = sum(
        1
        for e in entries
        if (e.last_used_at or e.created_at) < stale_cutoff
    )

    known_clusters = {e.intent_cluster for e in entries}
    bucket: dict[str, list[Task]] = {}
    for t in tasks:
        cluster = getattr(t, "intent_cluster", None) or _infer_cluster(t)
        if cluster and cluster not in known_clusters:
            bucket.setdefault(cluster, []).append(t)
    coverage_gaps = [
        Gap(
            intent_cluster=c,
            task_count=len(ts),
            last_seen=max((t.created_at for t in ts), default=None),
        )
        for c, ts in sorted(bucket.items(), key=lambda kv: -len(kv[1]))
    ]

    return Report(
        generated_at=now,
        total_entries=total,
        delta_7d=deltas[7],
        delta_30d=deltas[30],
        top_entries=top_entries,
        reuse_rate=reuse_rate,
        tasks_consulting_kb=len(consulted),
        tasks_total=tasks_total,
        avg_confidence=avg_confidence,
        stale_entries=stale_entries,
        coverage_gaps=coverage_gaps,
    )


def _infer_cluster(task: Task) -> str | None:
    return getattr(task, "intent_cluster", None)


# --------------------------------------------------------------------------
# Dashboard widget
# --------------------------------------------------------------------------


def _bar(value: float, width: int = 20) -> str:
    return "#" * int(round(max(0.0, min(1.0, value)) * width))


def render_dashboard(report: Report, width: int = 64) -> str:
    lines = [
        "KB REPORT".center(width, "="),
        f"generated {report.generated_at:%Y-%m-%d %H:%M %Z}",
        "",
        f"entries           {report.total_entries:>8}"
        f"   (7d +{report.delta_7d}, 30d +{report.delta_30d})",
        f"reuse rate        {report.reuse_rate:>7.1%}"
        f"   ({report.tasks_consulting_kb}/{report.tasks_total} tasks)",
        f"avg confidence    {report.avg_confidence:>7.2f}  {_bar(report.avg_confidence)}",
        f"stale (>{STALE_AFTER_DAYS}d) {report.stale_entries:>4}",
        "",
        f"top {TOP_N} entries by use_count",
    ]
    if report.top_entries:
        max_use = max(u for _, u in report.top_entries) or 1
        for entry_id, use in report.top_entries:
            lines.append(f"  {entry_id:<28} {use:>5}  {_bar(use / max_use, 16)}")
    else:
        lines.append("  (no entries)")

    lines += ["", f"coverage gaps ({len(report.coverage_gaps)})"]
    if report.coverage_gaps:
        for g in report.coverage_gaps:
            lines.append(
                f"  {g.intent_cluster:<28} {g.task_count:>4} tasks"
                f"  -> kb-report --generate-for {g.intent_cluster}"
            )
    else:
        lines.append("  (none)")
    lines.append("=" * width)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Weekly markdown export
# --------------------------------------------------------------------------


def render_weekly_markdown(report: Report, week_ending: datetime | None = None) -> str:
    week_ending = week_ending or report.generated_at
    out = [
        f"# KB weekly report — week ending {week_ending:%Y-%m-%d}",
        "",
        "## Summary",
        "",
        f"- Total entries: **{report.total_entries}**",
        f"- New in last 7 days