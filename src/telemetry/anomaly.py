```python
#!/usr/bin/env python3
"""report.py — daily report + drift/regression detector.

Drift detector
--------------
Loads the last 14 daily snapshots and flags any metric that deviates
> 2 standard deviations from its trailing 7-day mean.  Tracked metrics:

  * duration_p95          (ms)
  * token_per_task        (tokens / task)
  * retry_rate            (retries / attempts)
  * error_class distribution (per-class share of tasks)

On flag, writes `alerts/<ts>.md` containing the offending metric, the
baseline (trailing 7-day mean / std / band), and the top-5 tasks from the
offending day that contributed to the deviation.

Usage
-----
    python report.py --alerts          # run detector, write alerts/<ts>.md
    python report.py --alerts --dry-run
    python report.py --widget          # 14-day sparkline widget (HTML/MD)
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

SNAPSHOT_DIR = Path("snapshots")
ALERT_DIR = Path("alerts")

WINDOW = 14          # snapshots loaded for the detector / widget
BASELINE_DAYS = 7    # trailing mean window
SIGMA = 2.0          # deviation threshold
TOP_N_TASKS = 5      # contributing tasks written into the alert

METRICS: Tuple[str, ...] = (
    "duration_p95",
    "token_per_task",
    "retry_rate",
)
ERROR_CLASS_METRIC = "error_class"


# --------------------------------------------------------------------------
# snapshot loading
# --------------------------------------------------------------------------

@dataclass
class Snapshot:
    day: date
    duration_p95: float = 0.0
    token_per_task: float = 0.0
    retry_rate: float = 0.0
    error_class: Dict[str, float] = field(default_factory=dict)
    tasks: List[dict] = field(default_factory=list)

    def value(self, metric: str) -> float:
        if metric == ERROR_CLASS_METRIC:
            return 0.0
        return float(getattr(self, metric, 0.0) or 0.0)


def _parse_day(name: str) -> Optional[date]:
    stem = Path(name).stem
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(stem, fmt).date()
        except ValueError:
            continue
    return None


def load_snapshots(limit: int = WINDOW) -> List[Snapshot]:
    """Load the most recent `limit` daily snapshots, oldest first."""
    if not SNAPSHOT_DIR.is_dir():
        return []

    snaps: List[Snapshot] = []
    for path in sorted(SNAPSHOT_DIR.glob("*.json")):
        day = _parse_day(path.name)
        if day is None:
            continue
        try:
            raw = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        snaps.append(
            Snapshot(
                day=day,
                duration_p95=raw.get("duration_p95", 0.0),
                token_per_task=raw.get("token_per_task", 0.0),
                retry_rate=raw.get("retry_rate", 0.0),
                error_class=raw.get("error_class", {}) or {},
                tasks=raw.get("tasks", []) or [],
            )
        )

    snaps.sort(key=lambda s: s.day)
    return snaps[-limit:]


# --------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------

def _mean_std(values: Sequence[float]) -> Tuple[float, float]:
    if not values:
        return 0.0, 0.0
    mean = statistics.fmean(values)
    std = statistics.pstdev(values) if len(values) > 1 else 0.0
    return mean, std


def _fmt(metric: str, value: float) -> str:
    if metric == "retry_rate":
        return f"{value:.3%}"
    if metric == "token_per_task":
        return f"{value:,.0f} tok/task"
    if metric == "duration_p95":
        return f"{value:,.0f} ms"
    return f"{value:.4f}"


# --------------------------------------------------------------------------
# deviation detection
# --------------------------------------------------------------------------

@dataclass
class Deviation:
    metric: str
    label: str
    day: date
    value: float
    baseline_mean: float
    baseline_std: float
    sigma: float
    direction: str
    contributors: List[Tuple[str, float]] = field(default_factory=list)

    def band(self) -> Tuple[float, float]:
        return (
            self.baseline_mean - self.sigma * self.baseline_std,
            self.baseline_mean + self.sigma * self.baseline_std,
        )


def _series(snaps: Sequence[Snapshot], metric: str, day: date) -> List[float]:
    """Trailing BASELINE_DAYS values strictly before `day`."""
    prior = [s for s in snaps if s.day < day]
    tail = prior[-BASELINE_DAYS:]
    return [s.value(metric) for s in tail]


def detect(snaps: Sequence[Snapshot]) -> List[Deviation]:
    """Flag every metric of the newest snapshot that breaks the 2σ band."""
    if not snaps:
        return []

    latest = snaps[-1]
    deviations: List[Deviation] = []

    for metric in METRICS:
        baseline = _series(snaps, metric, latest.day)
        if len(baseline) < 2:
            continue
        mean, std = _mean_std(baseline)
        if std <= 0:
            continue
        value = latest.value(metric)
        z = (value - mean) / std
        if abs(z) <= SIGMA:
            continue
        deviations.append(
            Deviation(
                metric=metric,
                label=metric,
                day=latest.day,
                value=value,
                baseline_mean=mean,
                baseline_std=std,
                sigma=SIGMA,
                direction="high" if z > 0 else "low",
                contributors=_contributors(latest, metric, z),
            )
        )

    # error_class distribution: flag per-class shares
    classes = sorted({c for s in snaps for c in s.error_class})
    for cls in classes:
        baseline = [
            s.error_class.get(cls, 0.0)
            for s in [x for x in snaps if x.day < latest.day][-BASELINE_DAYS:]
        ]
        if len(baseline) < 2:
            continue
        mean, std = _mean_std(baseline)
        if std <= 0:
            continue
        value = latest.error_class.get(cls, 0.0)
        z = (value - mean) / std
        if abs(z) <= SIGMA:
            continue
        deviations.append(
            Deviation(
                metric=f"{ERROR_CLASS_METRIC}:{cls}",
                label=f"error_class[{cls}]",
                day=latest.day,
                value=value,
                baseline_mean=mean,
                baseline_std=std,
                sigma=SIGMA,
                direction="high" if z > 0 else "low",
                contributors=_contributors(latest, ERROR_CLASS_METRIC, z, cls=cls),
            )
        )

    return deviations


def _contributors(
    snap: Snapshot,
    metric: str,
    z: float,
    cls: Optional[str] = None,
) -> List[Tuple[str, float]]:
    """Top-N tasks from `snap` driving the deviation."""
    rows: List[Tuple[str, float]] = []
    for task in snap.tasks:
        name = str(task.get("id") or task.get("name") or "?")