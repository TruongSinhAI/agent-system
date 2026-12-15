"""Per-task-type metrics: histogram collector, windowed report, dashboard tiles.

Replaces the previous aggregate-only reporter. Every task_type record is folded
into a per-type duration histogram plus counters, persisted as JSON Lines to
``metrics/history/{YYYY-MM-DD}.jsonl``.

CLI:
    python metrics/reporter.py record --task-type X --duration-ms 1200 ...
    python metrics/reporter.py report --window 7d
    python metrics/reporter.py dashboard --window 7d
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
HISTORY_DIR = METRICS_DIR / "history"

P95_RISE_THRESHOLD = 0.25
COST_RISE_THRESHOLD = 0.15

SPARK_RAMP = "▁▂▃▄▅▆▇█"


# --------------------------------------------------------------------------
# duration histogram (log2 buckets, geometric interpolation)
# --------------------------------------------------------------------------
class DurationHistogram:
    def __init__(self) -> None:
        self._counts: List[int] = []
        self._n = 0
        self._sum = 0.0
        self._min = math.inf
        self._max = 0.0

    def add(self, ms: float) -> None:
        ms = max(float(ms), 0.0)
        idx = max(1, int(math.floor(math.log2(ms))) + 1) if ms > 0 else 1
        while len(self._counts) < idx:
            self._counts.append(0)
        self._counts[idx - 1] += 1
        self._n += 1
        self._sum += ms
        self._min = min(self._min, ms)
        self._max = max(self._max, ms)

    def merge(self, other: "DurationHistogram") -> None:
        while len(self._counts) < len(other._counts):
            self._counts.append(0)
        for i, c in enumerate(other._