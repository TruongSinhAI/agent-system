near_miss.py — Soft-failure ("near-miss") detection for task telemetry.

Motivation
----------
A binary success/failure metric hides degradation: a run that succeeds on the
fourth retry, takes 6x the normal latency, burns 3x the tokens, or returns an
empty-but-successful payload all count as "success".  Over time the reported
success rate stays pinned at 100% while the system quietly rots.

This module adds four *independent* near-miss signals, emits one verdict per
run to ``metrics/near_misses.jsonl``, and exposes the aggregates needed by the
"Silent Degradation" dashboard widget.

Signals
-------
1. ``retry``            retry_count > 0 even though the run finally succeeded.
2. ``latency``          wall-clock latency > 3x the p95 of the trailing 7-day
                        window for the same ``task_signature``.
3. ``spend``            token/cost spend > 2x the trailing 7-day median.
4. ``validation``       output validation warnings present, or the result was
                        empty while still marked successful (post-hoc
                        validation required).

A run is a near miss when at least one signal fires (``NEAR_MISS_MIN_SIGNALS``
is configurable).  Each near miss carries a ``severity`` score in ``[0, 1]``
derived from the weighted magnitude of every signal that fired, so that a
3x-latency run with a retry is ranked above a bare retry.  Near misses are
persisted as ``near_miss`` records and are surfaced by
``kb stats --near-misses``.

Threshold rule
--------------
Any ``task_signature`` that accumulates ``NEAR_MISS_SIGNATURE_THRESHOLD``
(default 3) near misses inside ``NEAR_MISS_SIGNATURE_WINDOW`` (default 24h) is
promoted into the daily report by ``build_daily_report`` /
``threshold_rule``.  The rule is deliberately independent of severity: three
minor near misses on the same signature are a pattern, not noise.

Telemetry hook
--------------
Callers that observe degradation directly (rather than through a scored run)
use ``record_near_miss(task_id, kind, detail)``.  It fires for:

* ``retry``      — retry_count > 0 on a run that ultimately succeeded,
* ``warn_log``   — any WARN-level log line emitted during the task,
* ``fallback``   — a fallback code path was taken,
* ``slow``       — duration > 3x the rolling p95 for that ``task_signature``,
* ``validation`` — output validation warning / post-hoc validation required.

Every hook fires an append-only line to ``telemetry/near_misses.jsonl``.
``near-miss report --window 7d`` reads that file back and groups the counts by
``kind``, by ``task_type`` and by ``task_signature``.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "NearMissVerdict",
    "NearMissSignal",
    "NearMissKind",
    "NearMissRecord",
    "NearMissDetector",
    "score_run",
    "NearMissRecorder",
    "TrailingBaseline",
    "compute_health",
    "build_health_router",
    "silent_degradation_widget",
    "record_near_miss",
    "near_miss_report",
    "threshold_rule",
    "build_daily_report",
]

NEAR_MISS_MIN_SIGNALS = int(os.environ.get("NEAR_MISS_MIN_SIGNALS", "1"))
NEAR_MISS_LATENCY_FACTOR = float(os.environ.get("NEAR_MISS_LATENCY_FACTOR", "3.0"))
NEAR_MISS_SPEND_FACTOR = float(os.environ.get("NEAR_MISS_SPEND_FACTOR", "2.0"))
NEAR_MISS_SIGNATURE_THRESHOLD = int(os.environ.get("NEAR_MISS_SIGNATURE_THRESHOLD", "3"))
NEAR_MISS_SIGNATURE_WINDOW = timedelta(hours=int(os.environ.get("NEAR_MISS_SIGNATURE_WINDOW_H", "24")))

# Per-signal weights used to compose the severity score.
SIGNAL_WEIGHTS: Dict[str, float] = {
    "retry": 0.25,
    "latency": 0.35,
    "spend": 0.25,
    "validation": 0.30,
    "warn_log": 0.15,
    "fallback": 0.20,
    "slow": 0.35,
}

NEAR_MISS_KINDS = (
    "retry",
    "latency",
    "spend",
    "validation",
    "warn_log",
    "fallback",
    "slow",
)

NearMissKind = str
NearMissSignal = str


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class NearMissSignal:
    """A single fired signal, with the magnitude that drove it."""

    kind: NearMissKind
    observed: float
    threshold: float
    weight: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "observed": self.observed,
            "threshold": self.threshold,
            "weight": self.weight,
        }


@dataclass
class NearMissVerdict:
    """Per-run verdict: which signals fired and the composed severity."""

    task_id: str
    task_type: str
    task_signature: str
    is_near_miss: bool
    severity: float
    signals: List[NearMissSignal] = field(default_factory=list)
    detail: str = ""
    ts: datetime = field(default_factory=_utcnow)

    @property
    def kinds(self) -> List[str]:
        return [s.kind for s in self.signals]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "record": "near_miss",
            "task_id": self.task_id,
            "task_type": self.task_type,
            "task_signature": self.task_signature,
            "is_near_miss": self.is_near_miss,
            "severity": round(self.severity, 4),
            "signals": [s.to_dict() for s in self.signals],
            "kinds": self.kinds,
            "detail": self.detail,
            "ts": _as_utc(self.ts).isoformat(),
        }


@dataclass
class NearMissRecord:
    """Persisted near-miss record (``near_miss`` kind in the store)."""

    task_id: str
    task_type: str
    task_signature: str
    severity: float
    kinds: List[str]
    detail: str = ""
    ts: datetime = field(default_factory=_utcnow)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "record": "near_miss",
            "task_id": self.task_id,
            "task_type": self.task_type,
            "task_signature": self.task_signature,
            "severity": round(self.severity, 4),
            "kinds": list(self.kinds),
            "detail": self.detail,
            "ts": _as_utc(self.ts).isoformat(),
        }


class TrailingBaseline:
    """Rolling per-signature baseline (p95 latency, median token cost)."""

    def __init__(self, window: timedelta = timedelta(days=7)) -> None:
        self.window = window
        self._latency: Dict[str, List[float]] = defaultdict(list)
        self._cost: Dict[str, List[float]] = defaultdict(list)
        self._lock = threading.Lock()

    def observe(self, task_signature: str, duration: float,