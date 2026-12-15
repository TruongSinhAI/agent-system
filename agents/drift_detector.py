```python
#!/usr/bin/env python3
"""
drift_detector.py — scheduled drift detector for task telemetry.

Cron (hourly, at :05):
    5 * * * *  cd /srv/agent && /srv/agent/.venv/bin/python drift_detector.py >> /var/log/drift_detector.log 2>&1

Behaviour
---------
1. Reads `logs/tasks.jsonl` (one JSON object per line).
2. Buckets records into 1-hour windows and computes a rolling 24h
   (24 consecutive hourly windows) mean and stddev for:
       duration_ms, token_cost, retry_count
3. Compares each metric against the 30-day baseline in
   `state/baseline.json`.
4. A metric is "breached" when its rolling value exceeds
       baseline_mean + 2 * baseline_stddev
   Three consecutive breached windows for the same metric raise an alert,
   appended to `logs/drift_alerts.jsonl`.
5. On alert, the next 20 task records are tagged with `drift` so the cause
   is traceable.
6. `--backfill` reconstructs the baseline from existing logs on first run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import pstdev
from typing import Dict, Iterable, List, Optional

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

ROOT = Path(os.environ.get("DRIFT_ROOT", Path(__file__).resolve().parent))

TASKS_LOG = ROOT / "logs" / "tasks.jsonl"
ALERTS_LOG = ROOT / "logs" / "drift_alerts.jsonl"
BASELINE_FILE = ROOT / "state" / "baseline.json"

METRICS = ("duration_ms", "token_cost", "retry_count")

WINDOW_HOURS = 24          # rolling window length
BASELINE_DAYS = 30         # baseline horizon
SIGMA = 2.0                # breach threshold in stddevs
CONSECUTIVE_BREACHES = 3   # windows before alerting
TAG_SPAN = 20              # task records tagged after an alert
FLOOR_STDDEV = 1e-9        # avoids zero-stddev false positives


# --------------------------------------------------------------------------
# Log helpers
# --------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(record: dict) -> Optional[datetime]:
    raw = record.get("ts") or record.get("timestamp") or record.get("created_at")
    if not raw:
        return None
    try:
        if isinstance(raw, (int, float)):
            return datetime.fromtimestamp(raw, tz=timezone.utc)
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def read_jsonl(path: Path) -> Iterable[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"[warn] {path}:{lineno}: unparseable line skipped", file=sys.stderr)


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def rewrite_jsonl(path: Path, records: Iterable[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Windowing
# --------------------------------------------------------------------------

def hour_bucket(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def window_key(dt: datetime) -> str:
    return hour_bucket(dt).strftime("%Y-%m-%dT%H:00Z")


def metric_value(record: dict, metric: str) -> Optional[float]:
    val = record.get(metric)
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Baseline
# --------------------------------------------------------------------------

@dataclass
class Baseline:
    generated_at: str = ""
    horizon_days: int = BASELINE_DAYS
    sample_count: int = 0
    metrics: Dict[str, Dict[str, float]] = field(default_factory=dict)

    @staticmethod
    def load(path: Path) -> Optional["Baseline"]:
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        bl = Baseline(
            generated_at=raw.get("generated_at", ""),
            horizon_days=raw.get("horizon_days", BASELINE_DAYS),
            sample_count=raw.get("sample_count", 0),
            metrics=raw.get("metrics", {}),
        )
        return bl if bl.metrics else None

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def threshold(self, metric: str) -> Optional[float]:
        entry = self.metrics.get(metric)
        if not entry:
            return None
        mean = float(entry["mean"])
        sd = max(float(entry["stddev"]), FLOOR_STDDEV)
        return mean + SIGMA * sd


def build_baseline(records: Iterable[dict], now: datetime) -> Baseline:
    cutoff = now - timedelta(days=BASELINE_DAYS)
    buckets: Dict[str, Dict[str, List[float]]] = {m: [] for m in METRICS}
    count = 0
    for rec in records:
        ts = _parse_ts(rec)
        if ts is None or ts < cutoff or ts > now:
            continue
        count += 1
        for metric in METRICS:
            val = metric_value(rec, metric)
            if val is not None:
                buckets[metric].append(val)

    metrics: Dict[str, Dict[str, float]] = {}
    for metric, values in buckets.items():
        if not values:
            continue
        mean = sum(values) / len(values)
        sd = pstdev(values) if len(values) > 1 else 0.0
        metrics[metric] = {
            "mean": round(mean, 6),
            "stddev": round(sd, 6),
            "samples": len(values),
        }
    return Baseline(
        generated_at=now.isoformat(),
        horizon_days=BASELINE_DAYS,
        sample_count=count,
        metrics=metrics,
    )


# --------------------------------------------------------------------------
# Drift evaluation
# --------------------------------------------------------------------------

@dataclass
class WindowStat:
    key: str
    samples: int
    values: Dict[str, float]   # rolling mean
    stddevs: Dict[str, float]  # rolling stddev


def rolling_windows(records: List[dict], now: datetime) -> List[WindowStat]:
    """Group records by hour, then emit one rolling-24h stat per hour end."""
    by_hour: Dict[datetime, List[dict]] = {}
    for rec in records:
        ts = _parse_ts(rec)
        if ts is None:
            continue
        by_hour.setdefault(hour_bucket(ts), []).append(rec)

    if not by_hour:
        return []

    stats: List[WindowStat] = []
    for end_hour in sorted(by_hour):
        start = end_hour - timedelta(hours=WINDOW_HOURS - 1)
        windowed = [r for h, rs in by_hour.items() if start <= h <= end_hour for r in rs]
        if not windowed:
            continue
        means, sds, samples = {}, {}, 0
        for metric in METRICS:
            vals = [v for v in (metric_value(r, metric) for r in windowed) if