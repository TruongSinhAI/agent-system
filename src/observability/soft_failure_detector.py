```python
"""Soft-failure scorer and metrics CLI.

A "soft failure" is a task that *succeeded* (no hard failure) but exhibited a
degradation signal:

  * retries > 0
  * tool_calls > 2x the median tool_calls for that task type
  * duration_ms > p90 of duration_ms for that task type
  * self-reported confidence < 0.8

Records are appended to ``data/soft_failures.jsonl`` with the fields
``{task_id, type, duration_ms, tool_calls, retries, confidence, timestamp}``.

They are surfaced by ``metrics soft-failures --window 7d``, which prints the
top 10 recurring signatures.  This is the only source of signal while hard
failures are zero.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SOFT_FAILURES_PATH = os.path.join("data", "soft_failures.jsonl")

CONFIDENCE_THRESHOLD = 0.8
TOOL_CALL_MULTIPLIER = 2.0
WALL_TIME_QUANTILE = 0.90
WINDOW_SECONDS = {"h": 3600, "d": 86400, "w": 604800, "m": 2592000}
DEFAULT_WINDOW = "7d"
TOP_N = 10


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    type: str
    duration_ms: int
    tool_calls: int
    retries: int
    confidence: float
    timestamp: str
    succeeded: bool = True

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


@dataclass(frozen=True)
class SoftFailure:
    task_id: str
    type: str
    duration_ms: int
    tool_calls: int
    retries: int
    confidence: float
    timestamp: str
    signals: Tuple[str, ...] = field(default_factory=tuple)

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


# --------------------------------------------------------------------------- #
# Baselines
# --------------------------------------------------------------------------- #
def median(values: Sequence[float]) -> float:
    return statistics.median(values) if values else 0.0


def quantile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = q * (len(ordered) - 1)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] * (1 - frac) + ordered[high] * frac)


def build_baselines(records: Iterable[TaskRecord]) -> Dict[str, Dict[str, float]]:
    """Per-task-type baselines: median tool calls and p90 wall time."""
    by_type: Dict[str, List[TaskRecord]] = defaultdict(list)
    for rec in records:
        by_type[rec.type].append(rec)
    return {
        ttype: {
            "tool_calls_median": median([r.tool_calls for r in recs]),
            "duration_p90": quantile([r.duration_ms for r in recs], WALL_TIME_QUANTILE),
        }
        for ttype, recs in by_type.items()
    }


# --------------------------------------------------------------------------- #
# Scorer
# --------------------------------------------------------------------------- #
def score(record: TaskRecord, baselines: Dict[str, Dict[str, float]]) -> Optional[SoftFailure]:
    """Return a SoftFailure when *record* succeeded but showed degradation."""
    if not record.succeeded:
        return None

    base = baselines.get(record.type, {"tool_calls_median": 0.0, "duration_p90": 0.0})
    signals: List[str] = []

    if record.retries > 0:
        signals.append("retries")
    if record.tool_calls > TOOL_CALL_MULTIPLIER * base["tool_calls_median"]:
        signals.append("tool_calls")
    if base["duration_p90"] and record.duration_ms > base["duration_p90"]:
        signals.append("wall_time")
    if record.confidence < CONFIDENCE_THRESHOLD:
        signals.append("low_confidence")

    if not signals:
        return None

    return SoftFailure(
        task_id=record.task_id,
        type=record.type,
        duration_ms=record.duration_ms,
        tool_calls=record.tool_calls,
        retries=record.retries,
        confidence=record.confidence,
        timestamp=record.timestamp,
        signals=tuple(signals),
    )


def signature(failure: SoftFailure) -> str:
    return f"{failure.type}:{'+'.join(sorted(failure.signals))}"


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
def append_soft_failures(failures: Sequence[SoftFailure], path: str = SOFT_FAILURES_PATH) -> None:
    if not failures:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for failure in failures:
            handle.write(json.dumps({
                "task_id": failure.task_id,
                "type": failure.type,
                "duration_ms": failure.duration_ms,
                "tool_calls": failure.tool_calls,
                "retries": failure.retries,
                "confidence": failure.confidence,
                "timestamp": failure.timestamp,
            }, sort_keys=True) + "\n")


def load_soft_failures(path: str = SOFT_FAILURES_PATH) -> List[dict]:
    if not os.path.exists(path):
        return []
    out: List[dict] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


# --------------------------------------------------------------------------- #
# Windowing
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    spec = (spec or "").strip().lower()
    if not spec:
        return timedelta(days=7)
    unit = spec[-1]
    if unit not in WINDOW_SECONDS:
        raise ValueError(f"unsupported window unit in {spec!r} (use h/d/w/m)")
    try:
        amount = int(spec[:-1])
    except ValueError:
        raise ValueError(f"unsupported window {spec!r}") from None
    return timedelta(seconds=amount * WINDOW_SECONDS[unit])


def in_window(record: dict, cutoff: datetime) -> bool:
    raw = record.get("timestamp")
    if not raw:
        return False
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts >= cutoff


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def cmd_soft_failures(args: argparse.Namespace) -> int:
    cutoff = datetime.now(timezone.utc) - parse_window(args.window)
    records = [r for r in load_soft_failures(args.path) if in_window(r, cutoff)]

    if not records:
        print(f"no soft failures in the last {args.window}")
        return 0

    counts = Counter(signature({
        "type": r.get("type", "unknown"),
        "signals": tuple(sorted({
            "retries" if r.get("retries", 0) > 0 else "",
            "tool_calls" if r.get("tool_calls", 0) else "",
            "wall_time" if r.get("duration_ms", 0) else "",
            "low_confidence" if r.get("confidence", 1.0) < CONFIDENCE_THRESHOLD else "",
        }) - {""}),
    })) if False else Counter(
        "{}:{}".format(
            r.get("type", "unknown"),
            "+".join(sorted(
                s for s in (
                    "retries" if r.get("retries", 0) > 0 else None,
                    "tool_calls" if r.get("tool_calls", 0) else None,
                    "wall_time" if r.get("duration