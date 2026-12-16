```python
#!/usr/bin/env python3
"""
Success Ledger — weekly aggregation job.

Aggregates the last 7 days of task traces into per-task-class statistics, where a
"task class" is a cluster of runs sharing the same tool-sequence signature. For each
class it computes:

  * count            — number of runs in the window
  * p50 / p95        — median and 95th-percentile wall-clock latency (seconds)
  * mean_tokens      — mean token consumption across runs
  * efficiency_score — baseline_tokens / actual_tokens (mean tokens vs. baseline)
  * flag             — 'slow-but-stable' when p95 latency > 2x p50 latency

Outputs:
  * reports/weekly_ledger_<date>.md   — human-readable markdown report
  * reports/weekly_ledger.json        — machine-readable report
  * registers itself as a scheduled task (cron) via --install-cron

Success-path telemetry ledger:
  Every successful task run is appended to metrics/hourly.jsonl, one JSON object per
  (hour, task_type) bucket, carrying duration_ms, tool_calls, retries and token_cost
  aggregates plus the failure count (which stays 0 on the success path).

Dashboard widget 'Efficiency Drift':
  Renders a 7-day rolling z-score of duration_ms and tool-calls-per-task per
  task_type, alerting when z > 2 even though failures remain 0.

Usage:
    python success_ledger.py [--days 7] [--traces PATH] [--reports-dir DIR]
                             [--install-cron] [--cron-spec "0 6 * * 1"]
                             [--metrics-dir DIR] [--drift-window-days 7]
                             [--z-threshold 2.0] [--no-hourly]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_WINDOW_DAYS = 7
DEFAULT_TRACES_PATH = Path("data/traces.jsonl")
DEFAULT_REPORTS_DIR = Path("reports")
DEFAULT_BASELINE_TOKENS = 4096
DEFAULT_CRON_SPEC = "0 6 * * 1"  # Mondays 06:00
SLOW_BUT_STABLE_RATIO = 2.0

# Success-path telemetry ledger
DEFAULT_METRICS_DIR = Path("metrics")
HOURLY_LEDGER_NAME = "hourly.jsonl"

# 'Efficiency Drift' dashboard widget
DRIFT_WIDGET_NAME = "Efficiency Drift"
DEFAULT_DRIFT_WINDOW_DAYS = 7
DEFAULT_Z_THRESHOLD = 2.0

# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


@dataclass
class Trace:
    """A single recorded task run."""

    task_id: str
    started_at: datetime
    latency_s: float
    tokens: int
    tool_sequence: list[str]
    baseline_tokens: int = DEFAULT_BASELINE_TOKENS


@dataclass
class ClassStats:
    """Aggregated statistics for one task class."""

    signature: str
    count: int = 0
    latencies: list[float] = field(default_factory=list)
    tokens: list[int] = field(default_factory=list)
    baseline_tokens: list[int] = field(default_factory=list)

    # derived
    p50_latency_s: float = 0.0
    p95_latency_s: float = 0.0
    mean_tokens: float = 0.0
    mean_baseline_tokens: float = 0.0
    efficiency_score: float = 0.0
    flag: Optional[str] = None

    def finalize(self) -> None:
        self.p50_latency_s = _percentile(self.latencies, 50)
        self.p95_latency_s = _percentile(self.latencies, 95)
        self.mean_tokens = statistics.fmean(self.tokens) if self.tokens else 0.0
        self.mean_baseline_tokens = (
            statistics.fmean(self.baseline_tokens) if self.baseline_tokens else 0.0
        )
        actual = self.mean_tokens or 1.0
        self.efficiency_score = self.mean_baseline_tokens / actual
        if self.p50_latency_s > 0 and self.p95_latency_s > SLOW_BUT_STABLE_RATIO * self.p50_latency_s:
            self.flag = "slow-but-stable"


@dataclass
class SuccessTelemetry:
    """One successful task run, as recorded on the success path."""

    task_id: str
    task_type: str
    started_at: datetime
    duration_ms: float
    tool_calls: int
    retries: int
    token_cost: int
    failed: bool = False


@dataclass
class HourlyBucket:
    """Hourly aggregation of the success-path telemetry ledger."""

    hour: datetime
    task_type: str
    runs: int = 0
    duration_ms_total: float = 0.0
    tool_calls_total: int = 0
    retries_total: int = 0
    token_cost_total: int = 0
    failures: int = 0

    @property
    hour_key(self) -> str:
        return self.hour.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")

    @property
    mean_duration_ms(self) -> float:
        return self.duration_ms_total / self.runs if self.runs else 0.0

    @property
    tool_calls_per_task(self) -> float:
        return self.tool_calls_total / self.runs if self.runs else 0.0

    @property
    retries_per