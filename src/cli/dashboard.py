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

``kb stats``
------------
A second widget rendered from ``knowledge/base.jsonl`` with four panels:

1. Patterns    : top 10 recurring task patterns by ``prompt_hash`` with count
                 and mean duration.
2. Trend       : 7-day trend line of ``verified_success`` vs ``raw_success``.
3. Token cost  : token cost per task type with p50/p95.
4. Novel tasks : tasks flagged by the low-similarity retriever.

Usage
-----
    system dashboard
    system dashboard --json
    system dashboard --watch 5
    kb stats
    kb stats --export csv
"""

from __future__ import annotations

import argparse
import csv
import io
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

# ``kb stats`` widget
KB_BASE_PATH = os.path.join("knowledge", "base.jsonl")
PATTERN_TOP_N = 10              # top 10 recurring task patterns
TREND_DAYS = 7                  # 7-day verified vs raw success trend
NOVEL_SIMILARITY = 0.55         # retriever flags below this as novel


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


@dataclass
class KbRecord:
    """One line of ``knowledge/base.jsonl``."""
    day: date
    prompt_hash: str
    task_type: str
    duration_s: float
    tokens: int
    verified_success: bool
    raw_success: bool
    similarity: float
    novel: bool


@dataclass
class KbStats:
    """Everything the ``kb stats`` widget needs, gathered in one shot."""
    today: date
    records: List[KbRecord] = field(default_factory=list)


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
            ok = (seed % 1