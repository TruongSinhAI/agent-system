```python
#!/usr/bin/env python3
"""
watchdog_agent.py — scheduled watchdog for task telemetry.

Runs on a 15-minute cron. For every task_type it computes rolling 1-hour
windows over four metrics:

  * volume        — tasks completed per hour
  * success_rate  — successful tasks / total tasks
  * quality_p10   — 10th percentile of the quality score
  * latency_p95   — 95th percentile of the task latency

Each current window is compared against a 7-day trailing baseline for the
same task_type. An Alert is raised when any of the following trips:

  * volume drops by more than 60%      (current < 0.40 * baseline)
  * quality p10 drops by more than 25% (current < 0.75 * baseline)
  * latency p95 exceeds 2x baseline    (current > 2.00 * baseline)

Alerts are appended to alerts.jsonl and a notification hook is fired.

Baseline warm-up: no alerts fire until 7 days of data exist.

Cron (every 15 minutes):
    */15 * * * * /usr/bin/env python3 /opt/agents/watchdog_agent.py >> /var/log/watchdog.log 2>&1
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_DATA_DIR = Path(os.environ.get("WATCHDOG_DATA_DIR", "/var/lib/watchdog"))
DEFAULT_EVENTS = DEFAULT_DATA_DIR / "events.jsonl"
DEFAULT_ALERTS = DEFAULT_DATA_DIR / "alerts.jsonl"
DEFAULT_STATE = DEFAULT_DATA_DIR / "state.json"

WINDOW = timedelta(hours=1)          # rolling window size
BASELINE = timedelta(days=7)         # trailing baseline span
WARM_UP = timedelta(days=7)          # no alerts until this much data exists
STEP = timedelta(minutes=15)         # cron cadence

VOLUME_DROP = 0.60                   # alert when volume falls > 60%
QUALITY_DROP = 0.25                  # alert when quality p10 falls > 25%
LATENCY_MULTIPLIER = 2.0             # alert when latency p95 > 2x baseline

MIN_BASELINE_VOLUME = 5              # ignore baselines built on tiny samples
NOTIFICATION_HOOK = os.environ.get(
    "WATCHDOG_HOOK", "/opt/agents/hooks/notify.sh"
)


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class Event:
    task_type: str
    ts: datetime
    ok: bool
    quality: Optional[float]
    latency_ms: Optional[float]

    @staticmethod
    def parse(raw: dict) -> "Event":
        ts = raw.get("ts") or raw.get("timestamp")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return Event(
            task_type=str(raw["task_type"]),
            ts=ts,
            ok=bool(raw.get("ok", raw.get("success", False))),
            quality=raw.get("quality"),
            latency_ms=raw.get("latency_ms"),
        )


@dataclass
class Metrics:
    volume: int = 0
    success_rate: Optional[float] = None
    quality_p10: Optional[float] = None
    latency_p95: Optional[float] = None

    def as_dict(self) -> dict:
        return {
            "volume": self.volume,
            "success_rate": self.success_rate,
            "quality_p10": self.quality_p10,
            "latency_p95": self.latency_p95,
        }


@dataclass
class Alert:
    task_type: str
    reason: str
    metric: str
    current: float
    baseline: float
    ratio: float
    window_start: datetime
    fired_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    def as_dict(self) -> dict:
        return {
            "alert": True,
            "task_type": self.task_type,
            "reason": self.reason,
            "metric": self.metric,
            "current": self.current,
            "baseline": self.baseline,
            "ratio": round(self.ratio, 4),
            "window_start": self.window_start.isoformat(),
            "fired_at": self.fired_at.isoformat(),
        }


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

def load_events(path: Path, since: datetime) -> List[Event]:
    if not path.exists():
        return []
    events: List[Event] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
                ev = Event.parse(raw)
            except (json.JSONDecodeError, KeyError, ValueError):
                continue
            if ev.ts >= since:
                events.append(ev)
    return events


def group_by_type(events: Iterable[Event]) -> Dict[str, List[Event]]:
    out: Dict[str, List[Event]] = {}
    for ev in events:
        out.setdefault(ev.task_type, []).append(ev)
    return out


# --------------------------------------------------------------------------
# Metric computation
# --------------------------------------------------------------------------

def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def compute_metrics(events: Sequence[Event]) -> Metrics:
    m = Metrics(volume=len(events))
    if not events:
        return m
    ok = sum(1 for e in events if e.ok)
    m.success_rate = ok / len(events)
    m.quality_p10 = percentile([e.quality for e in events if e.quality is not None], 0.10)
    m.latency_p95 = percentile(
        [e.latency_ms for e in events if e.latency_ms is not None], 0.95
    )
    return m


# --------------------------------------------------------------------------
# Evaluation
# --------------------------------------------------------------------------

def evaluate(
    task_type: str,
    current: Metrics,
    baseline: Metrics,
    window_start: datetime,
) -> List[Alert]:
    alerts: List[Alert] = []

    if baseline.volume >= MIN_BASELINE_VOLUME and current.volume > 0:
        ratio = current.volume / baseline.volume
        if ratio < (1.0 - VOLUME_DROP):
            alerts.append(
                Alert(
                    task_type=task_type,
                    reason=f"volume dropped {round((1 - ratio) * 100, 1)}% (> {int(VOLUME_DROP * 100)}%)",
                    metric="volume",
                    current=float(current.volume),
                    baseline=float(baseline.volume),
                    ratio=ratio,
                    window_start=window_start,
                )
            )

    if (
        baseline.quality_p10
        and current.quality_p10 is not None
        and baseline.quality_p10 > 0
    ):
        ratio = current.quality_p10 / baseline.quality_p10
        if ratio < (1.0 - QUALITY_DROP):
            alerts.append(
                Alert(
                    task_type=task_type,
                    reason=f"quality p10 dropped {round((1 - ratio) * 100, 1)}% (> {int(QUALITY_DROP * 100)}%)",
                    metric="quality_p10",
                    current=current.quality_p10,
                    baseline=baseline.quality_p10,
                    ratio=ratio,
                    window_start=window_start,
                )
            )

    if baseline.latency_p95 and current.latency_p95 is not None:
        ratio = current.latency_p95 / baseline.latency_p95
        if ratio > LATENCY_MULTIPLIER:
            alerts.append(
                Alert(
                    task_type=task_type,
                    reason=f"latency p95 is {round(ratio, 2)}x baseline (>