```python
"""perf/profile.py — per-task stage timing instrumentation and profiling CLI.

Records stage-level durations (prompt_build, llm_call, tool_exec, post_process)
to metrics/timings.jsonl and exposes:

    perf.profile --by category            # p50/p95/max per stage, per category
    perf.profile --by stage               # p50/p95/max per stage, all categories
    perf.profile --regressions            # stages exceeding 3x 30-day median
    perf.profile --daily-report           # append regression flags to daily report

A stage is flagged as a regression when its current-window p50 exceeds
3x the trailing 30-day median for that (category, stage) pair.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

TIMINGS_PATH = Path(os.environ.get("PERF_TIMINGS", "metrics/timings.jsonl"))
DAILY_REPORT_PATH = Path(os.environ.get("PERF_DAILY_REPORT", "metrics/daily_report.md"))

STAGES: Tuple[str, ...] = ("prompt_build", "llm_call", "tool_exec", "post_process")

REGRESSION_MULTIPLIER = 3.0
MEDIAN_WINDOW_DAYS = 30


# --------------------------------------------------------------------------- #
# Recording
# --------------------------------------------------------------------------- #
@dataclass
class StageSpan:
    category: str
    stage: str
    started: float
    extra: Dict[str, object] = field(default_factory=dict)


class TimingRecorder:
    """Appends one JSON line per completed stage to metrics/timings.jsonl."""

    def __init__(self, path: Path = TIMINGS_PATH, enabled: bool = True) -> None:
        self.path = path
        self.enabled = enabled

    def write(
        self,
        *,
        task_id: str,
        category: str,
        stage: str,
        duration_ms: float,
        ok: bool = True,
        extra: Optional[Dict[str, object]] = None,
    ) -> None:
        if not self.enabled:
            return
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "task_id": task_id,
            "category": category,
            "stage": stage,
            "duration_ms": round(duration_ms, 3),
            "ok": ok,
        }
        if extra:
            record["extra"] = extra
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")

    @contextmanager
    def stage(
        self,
        *,
        task_id: str,
        category: str,
        stage: str,
        extra: Optional[Dict[str, object]] = None,
    ) -> Iterator[None]:
        started = time.perf_counter()
        ok = True
        try:
            yield
        except Exception:
            ok = False
            raise
        finally:
            self.write(
                task_id=task_id,
                category=category,
                stage=stage,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                ok=ok,
                extra=extra,
            )


RECORDER = TimingRecorder()


def new_task_id() -> str:
    return uuid.uuid4().hex[:12]


# --------------------------------------------------------------------------- #
# Reading / aggregation
# --------------------------------------------------------------------------- #
def read_records(path: Path = TIMINGS_PATH) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def summarize(durations: Sequence[float]) -> Dict[str, float]:
    return {
        "n": len(durations),
        "p50": round(percentile(durations, 0.50), 3),
        "p95": round(percentile(durations, 0.95), 3),
        "max": round(max(durations), 3) if durations else 0.0,
    }


def group_records(
    records: Iterable[dict],
    by: str,
) -> Dict[Tuple[str, str], List[float]]:
    """Returns {(group, stage): [durations]} where group is category or '*'.

    `by` is either "category" (group = task category) or "stage" (group = '*').
    """
    buckets: Dict[Tuple[str, str], List[float]] = {}
    for rec in records:
        if not rec.get("ok", True):
            continue
        stage = rec.get("stage")
        if stage not in STAGES:
            continue
        group = rec.get("category", "unknown") if by == "category" else "*"
        buckets.setdefault((group, stage), []).append(float(rec["duration_ms"]))
    return buckets


def profile(by: str = "category") -> List[Dict[str, object]]:
    buckets = group_records(read_records(), by)
    rows = []
    for (group, stage), durations in sorted(buckets.items()):
        row = {"group": group, "stage": stage}
        row.update(summarize(durations))
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- #
# Regression detection
# --------------------------------------------------------------------------- #
def _median_window(records: Iterable[dict], now: datetime) -> Tuple[List[dict], List[dict]]:
    cutoff = now - timedelta(days=MEDIAN_WINDOW_DAYS)
    baseline: List[dict] = []
    current: List[dict] = []
    for rec in records:
        ts = rec.get("ts")
        try:
            when = datetime.fromisoformat(ts)
        except (TypeError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when < cutoff:
            baseline.append(rec)
        else:
            current.append(rec)
    return baseline, current


def detect_regressions(
    records: Optional[Iterable[dict]] = None,
    *,
    now: Optional[datetime] = None,
    multiplier: float = REGRESSION_MULTIPLIER,
) -> List[Dict[str, object]]:
    """Flag (category, stage) pairs whose current p50 exceeds 3x the 30-day median."""
    now = now or datetime.now(timezone.utc)
    baseline, current = _median_window(
        read_records() if records is None else records, now
    )

    base_medians: Dict[Tuple[str, str], float] = {}
    for (group, stage), durations in group_records(baseline, "category").items():
        base_medians[(group, stage)] = statistics.median(durations)

    flags: List[Dict[str, object]] = []
    for (group, stage), durations in group_records(current, "category").items():
        base = base_medians.get((group, stage))
        if not base or base <= 0:
            continue
        current_p50 = percentile(durations, 0.50)
        if current_p50 > multiplier * base:
            flags.append(
                {
                    "category": group,
                    "stage": stage,
                    "median_30d_ms": round(base, 