```python
#!/usr/bin/env python3
"""
Daily anomaly detector.

Runs as a daily cron job (``0 6 * * *``) and compares today's pipeline metrics
against a 14-day trailing baseline:

  * volume          -- total tasks completed
  * success_rate    -- completed / (completed + failed)
  * p95_latency_ms  -- 95th percentile task latency

Baseline statistics are the 14-day trailing MEDIAN and a robust scale
estimate (1.4826 * MAD). A metric is flagged when its robust z-score
exceeds the 3-sigma threshold (``--sigma 3.0``).

Alerts are appended, one JSON object per line, to ``alerts.jsonl``.

The same run refreshes the ``Trends`` dashboard widget, which renders a
14-day sparkline of volume and p95 latency.

CLI
---
    anomalies                 # run the daily check (cron entry point)
    anomalies --explain       # print z-score contribution per metric and the
                              # top three task types driving any deviation
    anomalies --install-cron  # register the 0 6 * * * crontab entry

Cron entry installed by --install-cron:

    0 6 * * * /usr/bin/env python3 /opt/pipeline/anomalies.py --quiet >> /var/log/anomalies.log 2>&1
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

TRAILING_DAYS = 14
SIGMA_THRESHOLD = 3.0
ALERTS_PATH = os.environ.get("ANOMALIES_ALERTS", "alerts.jsonl")
METRICS_STORE = os.environ.get("ANOMALIES_METRICS", "metrics.jsonl")
DASHBOARD_WIDGET = "Trends"
SPARKLINE_BINS = 14
SPARKLINE_RAMP = " .:-=+*#%@"
TOP_N_TASK_TYPES = 3

CRON_SCHEDULE = "0 6 * * *"

METRIC_WEIGHTS: Dict[str, float] = {
    # Relative influence of each metric on the composite deviation score.
    "volume": 0.35,
    "success_rate": 0.40,
    "p95_latency_ms": 0.25,
}


# --------------------------------------------------------------------------- #
# Data access
# --------------------------------------------------------------------------- #

@dataclass
class DayRecord:
    day: date
    volume: int = 0
    succeeded: int = 0
    failed: int = 0
    latencies: List[float] = field(default_factory=list)
    by_task_type: Dict[str, Dict[str, float]] = field(default_factory=dict)

    @property
    def success_rate(self) -> float:
        total = self.succeeded + self.failed
        return (self.succeeded / total) if total else 0.0

    @property
    def p95_latency_ms(self) -> float:
        if not self.latencies:
            return 0.0
        ordered = sorted(self.latencies)
        idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
        return ordered[idx]

    def as_metrics(self) -> Dict[str, float]:
        return {
            "volume": float(self.volume),
            "success_rate": self.success_rate,
            "p95_latency_ms": self.p95_latency_ms,
        }


def load_history(store: str = METRICS_STORE, days: int = TRAILING_DAYS) -> List[DayRecord]:
    """Load the trailing N days of per-day records from the metrics store."""
    records: Dict[date, DayRecord] = {}
    if not os.path.exists(store):
        return []
    with open(store, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                blob = json.loads(line)
            except json.JSONDecodeError:
                continue
            day = date.fromisoformat(blob["day"])
            rec = records.setdefault(day, DayRecord(day=day))
            rec.volume += int(blob.get("volume", 0))
            rec.succeeded += int(blob.get("succeeded", 0))
            rec.failed += int(blob.get("failed", 0))
            rec.latencies.extend(float(x) for x in blob.get("latencies", []))
            for task_type, stats in blob.get("by_task_type", {}).items():
                bucket = rec.by_task_type.setdefault(
                    task_type, {"volume": 0.0, "success_rate": 0.0, "p95_latency_ms": 0.0}
                )
                bucket["volume"] += float(stats.get("volume", 0.0))
                bucket["succeeded"] += float(stats.get("succeeded", 0.0))
                bucket["failed"] += float(stats.get("failed", 0.0))
                bucket["p95_latency_ms"] = max(
                    bucket["p95_latency_ms"], float(stats.get("p95_latency_ms", 0.0))
                )
    cutoff = date.today() - timedelta(days=days)
    return [records[d] for d in sorted(records) if d > cutoff]


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #

def robust_scale(values: Sequence[float], fallback: float = 1e-9) -> float:
    """1.4826 * MAD, a robust stand-in for sigma."""
    if len(values) < 2:
        return fallback
    med = statistics.median(values)
    mad = statistics.median(abs(v - med) for v in values)
    return max(1.4826 * mad, fallback)


def z_score(value: float, median: float, scale: float) -> float:
    return (value - median) / scale


def build_baseline(history: Sequence[DayRecord]) -> Dict[str, Dict[str, float]]:
    baseline: Dict[str, Dict[str, float]] = {}
    for metric in METRIC_WEIGHTS:
        series = [rec.as_metrics()[metric] for rec in history]
        med = statistics.median(series) if series else 0.0
        baseline[metric] = {
            "median": med,
            "sigma": robust_scale(series),
            "n": len(series),
            "series": series,
        }
    return baseline


# --------------------------------------------------------------------------- #
# Detection
# --------------------------------------------------------------------------- #

@dataclass
class MetricVerdict:
    metric: str
    today: float
    median: float
    sigma: float
    z: float
    contribution: float
    anomalous: bool


@dataclass
class Detection:
    day: date
    verdicts: List[MetricVerdict]
    top_task_types: List[Tuple[str, float, Dict[str, float]]]

    @property
    def anomalous(self) -> bool:
        return any(v.anomalous for v in self.verdicts)

    @property
    def composite(self) -> float:
        return sum(v.contribution for v in self.verdicts)


def explain_task_types(
    today: DayRecord, baseline: Dict[str, Dict[str, float]], top_n: int = TOP_N_TASK_TYPES
) -> List[Tuple[str, float, Dict[str, float]]]:
    """Rank task types by how strongly they push the composite deviation."""
    scored: List[Tuple[str, float, Dict[str, float]]] =