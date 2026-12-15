```python
"""Regression corpus: nightly snapshot sampling, dashboard widget, replay gate.

Adds:
  * ``corpus snapshot`` CLI command -- samples 25 tasks stratified across task
    classes and freezes prompt / expected-output schema / observed latency into
    ``corpus/nightly/<date>.json``.
  * ``RegressionCorpusWidget`` -- three-panel dashboard widget (sparkline pass
    rate, per-class p50/p95 with week-over-week delta, volume drift table).
  * ``replay_gate`` -- runs on every prompt or model change before deploy and
    blocks when any class drops below 90% of its frozen pass rate.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

SAMPLE_SIZE = 25
SPARKLINE_DAYS = 30
DRIFT_THRESHOLD = 0.40          # |volume - 7d mean| / 7d mean
DRIFT_WINDOW_DAYS = 7
PASS_RATE_FLOOR = 0.90          # fraction of frozen per-class pass rate
CORPUS_DIR = Path(os.environ.get("CORPUS_DIR", "corpus"))
NIGHTLY_DIR = CORPUS_DIR / "nightly"
SPARKLINE_GLYPHS = " .:-=+*#%@"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    task_class: str
    prompt: str
    expected_schema: Mapping[str, object]
    latency_ms: float
    passed: bool


@dataclass
class ClassStat:
    task_class: str
    volume: int
    p50_ms: float
    p95_ms: float
    pass_rate: float


@dataclass
class Snapshot:
    date: str
    sample_size: int
    records: List[TaskRecord]
    per_class: Dict[str, ClassStat] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "date": self.date,
            "sample_size": self.sample_size,
            "per_class": {
                name: {
                    "volume": s.volume,
                    "p50_ms": round(s.p50_ms, 3),
                    "p95_ms": round(s.p95_ms, 3),
                    "pass_rate": round(s.pass_rate, 5),
                }
                for name, s in sorted(self.per_class.items())
            },
            "records": [
                {
                    "task_id": r.task_id,
                    "task_class": r.task_class,
                    "prompt": r.prompt,
                    "expected_output_schema": r.expected_schema,
                    "observed_latency_ms": round(r.latency_ms, 3),
                    "passed": r.passed,
                }
                for r in self.records
            ],
        }


# --------------------------------------------------------------------------- #
# Stratified sampling
# --------------------------------------------------------------------------- #


def stratified_sample(
    records: Sequence[TaskRecord],
    sample_size: int = SAMPLE_SIZE,
) -> List[TaskRecord]:
    """Sample ``sample_size`` tasks proportional to per-class volume.

    Every class present in ``records`` receives at least one slot.  Rounding
    remainders are handed to the classes with the largest fractional part so
    the total is exact whenever ``sample_size >= number_of_classes``.
    """
    by_class: Dict[str, List[TaskRecord]] = {}
    for rec in records:
        by_class.setdefault(rec.task_class, []).append(rec)

    if not by_class:
        return []

    classes = sorted(by_class)
    total = len(records)
    n_classes = len(classes)

    if sample_size < n_classes:
        # Not enough budget for one-per-class: take the largest classes first.
        ranked = sorted(classes, key=lambda c: -len(by_class[c]))
        picked: List[TaskRecord] = []
        for cls in ranked[:sample_size]:
            picked.append(by_class[cls][0])
        return picked

    exact = {c: sample_size * len(by_class[c]) / total for c in classes}
    quota = {c: max(1, int(math.floor(exact[c]))) for c in classes}

    remainder = sample_size - sum(quota.values())
    order = sorted(classes, key=lambda c: (-(exact[c] - math.floor(exact[c])), c))
    for cls in order[:remainder]:
        quota[cls] += 1

    picked: List[TaskRecord] = []
    for cls in classes:
        pool = sorted(by_class[cls], key=lambda r: r.task_id)
        take = min(quota[cls], len(pool))
        picked.extend(pool[:take])

    return picked


# --------------------------------------------------------------------------- #
# Statistics helpers
# --------------------------------------------------------------------------- #


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[low])
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def summarise(records: Iterable[TaskRecord]) -> Dict[str, ClassStat]:
    grouped: Dict[str, List[TaskRecord]] = {}
    for rec in records:
        grouped.setdefault(rec.task_class, []).append(rec)

    out: Dict[str, ClassStat] = {}
    for cls, recs in grouped.items():
        lat = [r.latency_ms for r in recs]
        out[cls] = ClassStat(
            task_class=cls,
            volume=len(recs),
            p50_ms=percentile(lat, 0.50),
            p95_ms=percentile(lat, 0.95),
            pass_rate=(sum(1 for r in recs if r.passed) / len(recs)) if recs else 0.0,
        )
    return out


def week_over_week_delta(current: float, previous: Optional[float]) -> Optional[float]:
    if previous is None or previous == 0:
        return None
    return (current - previous) / previous


# --------------------------------------------------------------------------- #
# Snapshot write / read
# --------------------------------------------------------------------------- #


def nightly_path(day: date) -> Path:
    return NIGHTLY_DIR / f"{day.isoformat()}.json"


def write_snapshot(snapshot: Snapshot) -> Path:
    path = nightly_path(snapshot.date and date.fromisoformat(snapshot.date))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot.to_json(), indent=2, sort_keys=True))
    return path


def load_snapshot(day: date) -> Optional[Snapshot]:
    path = nightly_path(day)
    if not path.exists():
        return None
    raw = json.loads(path.read_text())
    records = [
        TaskRecord(
            task_id=r["task_id"],
            task_class=r["task_class"],
            prompt=r["prompt"],
            expected_schema=r["expected_output_schema"],
            latency_ms=r["observed_latency_ms"],
            passed=r["passed"],
        )
        for r in raw.get("records", [])
    ]
    per_class = {
        name: ClassStat(
            task_class=name,
            volume=s["volume"],
            p50_ms=s["p50_ms"],
            p95_ms=s["p95_ms"],
            pass_rate=s["pass_rate"],
        )
        for name, s in raw.get("per_class", {}).items()
    }
    return Snapshot(
        date=raw["date"],
        sample_size=raw.get("sample_size", len(records)),
        records=records,
        per_class=per_class,
   