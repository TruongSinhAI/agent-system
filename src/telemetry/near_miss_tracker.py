"""Near-miss detector and telemetry CLI.

Detects tasks that *succeeded* but tripped a soft degradation threshold:

  * retry_count > 0
  * latency_ms > p95 baseline for the task type
  * output length outside the expected [min, max] range
  * confidence_score below the low-confidence floor
  * schema-validation warnings present

Each event is appended to ``data/telemetry/near_misses.jsonl`` with the fields
``{task_id, ts, task_type, metric, value, threshold, recovered, retry_count}``
and is queryable through the CLI:

    system near-misses --window 7d --group-by task_type
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

TELEMETRY_DIR = Path("data/telemetry")
NEAR_MISS_FILE = TELEMETRY_DIR / "near_misses.jsonl"

# --------------------------------------------------------------------------
# Thresholds
# --------------------------------------------------------------------------

DEFAULT_THRESHOLDS: Dict[str, Dict[str, Any]] = {
    "retry_count": {"threshold": 0, "op": "gt"},
    "latency_ms": {"threshold": None, "op": "gt", "baseline": "p95"},
    "output_length": {"min": 1, "max": 65_536, "op": "outside"},
    "confidence_score": {"threshold": 0.75, "op": "lt"},
    "schema_warnings": {"threshold": 0, "op": "gt"},
}

METRIC_ORDER = (
    "retry_count",
    "latency_ms",
    "output_length",
    "confidence_score",
    "schema_warnings",
)

WINDOWS: Dict[str, timedelta] = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "3d": timedelta(days=3),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
}


# --------------------------------------------------------------------------
# Event model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskResult:
    """A completed task, successful by definition."""

    task_id: str
    task_type: str
    ts: datetime
    retry_count: int = 0
    latency_ms: Optional[float] = None
    output_length: Optional[int] = None
    confidence_score: Optional[float] = None
    schema_warnings: int = 0
    recovered: bool = True
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NearMiss:
    task_id: str
    ts: datetime
    task_type: str
    metric: str
    value: Any
    threshold: Any
    recovered: bool
    retry_count: int

    def to_json(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "ts": self.ts.astimezone(timezone.utc).isoformat(),
            "task_type": self.task_type,
            "metric": self.metric,
            "value": self.value,
            "threshold": self.threshold,
            "recovered": bool(self.recovered),
            "retry_count": int(self.retry_count),
        }


# --------------------------------------------------------------------------
# Detector
# --------------------------------------------------------------------------


class NearMissDetector:
    """Evaluates successful task results against soft degradation thresholds."""

    def __init__(
        self,
        thresholds: Optional[Mapping[str, Any]] = None,
        p95_baselines: Optional[Mapping[str, float]] = None,
        sink: Optional[Any] = None,
    ) -> None:
        self.thresholds: Dict[str, Any] = {
            metric: dict(cfg) for metric, cfg in DEFAULT_THRESHOLDS.items()
        }
        if thresholds:
            for metric, cfg in thresholds.items():
                self.thresholds.setdefault(metric, {}).update(cfg)
        self.p95_baselines: Dict[str, float] = dict(p95_baselines or {})
        self.sink = sink

    # -- threshold helpers -------------------------------------------------

    def latency_threshold(self, task_type: str) -> Optional[float]:
        cfg = self.thresholds.get("latency_ms", {})
        explicit = cfg.get("threshold")
        if explicit is not None:
            return float(explicit)
        baseline = self.p95_baselines.get(task_type)
        return float(baseline) if baseline is not None else None

    def _check(self, result: TaskResult) -> List[NearMiss]:
        events: List[NearMiss] = []

        def emit(metric: str, value: Any, threshold: Any) -> None:
            events.append(
                NearMiss(
                    task_id=result.task_id,
                    ts=result.ts,
                    task_type=result.task_type,
                    metric=metric,
                    value=value,
                    threshold=threshold,
                    recovered=result.recovered,
                    retry_count=result.retry_count,
                )
            )

        if result.retry_count > int(self.thresholds["retry_count"]["threshold"]):
            emit("retry_count", result.retry_count, self.thresholds["retry_count"]["threshold"])

        if result.latency_ms is not None:
            lat_thr = self.latency_threshold(result.task_type)
            if lat_thr is not None and result.latency_ms > lat_thr:
                emit("latency_ms", result.latency_ms, lat_thr)

        if result.output_length is not None:
            cfg = self.thresholds["output_length"]
            lo, hi = cfg["min"], cfg["max"]
            if result.output_length < lo or result.output_length > hi:
                emit("output_length", result.output_length, [lo, hi])

        if result.confidence_score is not None:
            conf_thr = self.thresholds["confidence_score"]["threshold"]
            if result.confidence_score < conf_thr:
                emit("confidence_score", result.confidence_score, conf_thr)

        if result.schema_warnings > int(self.thresholds["schema_warnings"]["threshold"]):
            emit(
                "schema_warnings",
                result.schema_warnings,
                self.thresholds["schema_warnings"]["threshold"],
            )

        return events

    # -- public API --------------------------------------------------------

    def detect(self, result: TaskResult) -> List[NearMiss]:
        return self._check(result)

    def observe(self, result: TaskResult) -> List[NearMiss]:
        """Detect near-misses and persist them."""
        events = self._check(result)
        for event in events:
            self._write(event)
        return events

    def observe_many(self, results: Iterable[TaskResult]) -> List[NearMiss]:
        events: List[NearMiss] = []
        for result in results:
            events.extend(self.observe(result))
        return events

    def _write(self, event: NearMiss) -> None:
        if self.sink is not None:
            self.sink(event)
            return
        TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        with NEAR_MISS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event.to_json(), sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# Query layer
# --------------------------------------------------------------------------


def parse_window(spec: str) -> timedelta:
    spec = spec.strip().lower()
    if spec in WINDOWS:
        return WINDOWS[spec]
    if spec.endswith("d"):
        return timedelta(days=int(spec[:-1]))
    if spec.endswith("h"):
        return timedelta(hours=int(spec[:-1]))
    raise ValueError(f"unsupported window: {spec!r}")


def iter_events(path: Path = NEAR_MISS_FILE) -> Iterable[Dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line