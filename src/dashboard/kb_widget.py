"""kb_report — knowledge-base health dashboard widget + weekly markdown export.

Provides:
  * compute_report()            -> Report dataclass (all metrics below)
  * render_dashboard()          -> terminal/panel widget text
  * render_status_dashboard()   -> four-panel `kb status` widget
  * render_weekly_markdown()    -> weekly markdown export
  * render_web_dashboard()      -> HTML fragment mounted at /kb
  * queue_distill_run()         -> queues a distill run for a coverage gap
  * CLI: kb report [--generate-for <cluster>] [--json] [--markdown] [--out PATH]
         kb status [--panel {all,entries,top,blind-spots,savings}]

Metrics exposed:
  total_entries, delta_7d, delta_30d, top_entries (10), reuse_rate,
  avg_confidence, stale_entries, coverage_gaps, growth_sparkline,
  blind_spots, prefetch_hits, tokens_saved, latency_ms_saved.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Callable, Iterable, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

STALE_AFTER_DAYS = 30
TOP_N = 10
DELTA_WINDOWS = (7, 30)
QUEUE_FILE = Path(os.environ.get("KB_DISTILL_QUEUE", ".kb/distill_queue.jsonl"))

# `kb status` panel ids. "all" renders every panel in order.
STATUS_PANELS = ("entries", "top", "blind-spots", "savings")
BLIND_SPOT_MIN_RUNS = 10

# Prefetch economics: one KB hit replaces a full retrieval + prompt expansion.
TOKENS_SAVED_PER_HIT = 1_850
LATENCY_MS_SAVED_PER_HIT = 420.0

SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"

# --------------------------------------------------------------------------
# Data access (override these to plug into the real store)
# --------------------------------------------------------------------------


@dataclass
class KBEntry:
    entry_id: str
    intent_cluster: str
    use_count: int = 0
    confidence: float = 0.0
    hit_count: int = 0
    task_type: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_used_at: datetime | None = None


@dataclass
class Task:
    task_id: str
    created_at: datetime
    kb_entries_consulted: Sequence[str] = ()
    task_type: str | None = None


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
class BlindSpot:
    task_type: str
    run_count: int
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
    growth_sparkline: list[int] = field(default_factory=list)
    top_by_hits: list[tuple[str, int, str | None]] = field(default_factory=list)
    blind_spots: list[BlindSpot] = field(default_factory=list)
    prefetch_hits: int = 0
    tokens_saved: int = 0
    latency_ms_saved: float = 0.0


def _delta(entries: Iterable[KBEntry], days: int, now: datetime) -> int:
    cutoff = now - timedelta(days=days)
    return sum(1 for e in entries if e.created_at >= cutoff