"""Near-miss telemetry for the task runner.

Records per-task attempt count, retry count, retry reason, wall-clock
duration and token cost for *every* task, including tasks that finish with
status ``success``.  Aggregates are flushed to ``metrics/daily.json`` once
per day, and any task that needed more than one attempt is surfaced as a
``near miss`` in the log even when it ultimately succeeded.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean
from typing import Any, Dict, Iterable, List, Optional

LOG = logging.getLogger("tasks.telemetry")
METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
DAILY_FILE = METRICS_DIR / "daily.json"


@dataclass
class TaskTelemetry:
    """Telemetry for a single task execution."""

    task_id: str
    attempts: int = 1
    retries: int = 0
    retry_reasons: List[str] = field(default_factory=list)
    duration_ms: int = 0
    tokens: int = 0
    status: str = "success"

    @property
    def is_near_miss(self) -> bool:
        return self.attempts > 1


class TelemetryRecorder:
    """Collects :class:`TaskTelemetry` records and emits daily aggregates."""

    def __init__(self, metrics_dir: Path = METRICS_DIR) -> None:
        self.metrics_dir = metrics_dir
        self.records: List[TaskTelemetry] = []
        self._day: str = self._today()

    # -- recording ------------------------------------------------------
    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    def record(
        self,
        task_id: str,
        *,
        attempts: int,
        retries: int,
        retry_reasons: Iterable[str],
        duration_ms: int,
        tokens: int,
        status: str = "success",
    ) -> TaskTelemetry:
        rec = TaskTelemetry(
            task_id=task_id,
            attempts=attempts,
            retries=retries,
            retry_reasons=list(retry_reasons),
            duration_ms=duration_ms,
            tokens=tokens,
            status=status,
        )
        self.records.append(rec)
        if rec.is_near_miss:
            LOG.warning(
                "near miss: task=%s attempts=%d retries=%d reasons=%s "
                "duration_ms=%d tokens=%d status=%s",
                task_id,
                rec.attempts,
                rec.retries,
                ",".join(rec.retry_reasons) or "-",
                rec.duration_ms,
                rec.tokens,
                rec.status,
            )
        return rec

    # -- timing helper --------------------------------------------------
    def timed(self, task_id: str, fn):
        """Run ``fn`` and record telemetry, retrying per its own policy."""
        start = time.monotonic()
        attempts = 0
        retries = 0
        reasons: List[str] = []
        tokens = 0
        status = "success"
        while True:
            attempts += 1
            try:
                result = fn()
                tokens += int(getattr(result, "tokens", 0) or 0)
                break
            except Exception as exc:  # noqa: BLE001
                status = "failed"
                if attempts > 1:
                    retries += 1
                reasons.append(type(exc).__name__)
                if attempts >= 5:
                    raise
        duration_ms = int((time.monotonic() - start) * 1000)
        self.record(
            task_id,
            attempts=attempts,
            retries=retries,
            retry_reasons=reasons,
            duration_ms=duration_ms,
            tokens=tokens,
            status=status,
        )
        return result

    # -- aggregation ----------------------------------------------------
    @staticmethod
    def _percentile(values: List[int], pct: float) -> int:
        if not values:
            return 0
        ordered = sorted(values)
        idx = min(len(ordered) - 1, max(0, int(round(pct / 100 * (len(ordered) - 1)))))
        return ordered[idx]

    def aggregate(self) -> Dict[str, Any]:
        records = self.records
        durations = [r.duration_ms for r in records]
        tokens = [r.tokens for r in records]
        reasons = Counter()
        for r in records:
            reasons.update(r.retry_reasons)
        total = len(records)
        successes = sum(1 for r in records if r.status == "success")
        return {
            "date": self._day,
            "tasks": total,
            "success_rate": (successes / total) if total else 0.0,
            "mean_attempts": mean([r.attempts for r in records]) if total else 0.0,
            "p50_ms": self._percentile(durations, 50),
            "p95_ms": self._percentile(durations, 95),
            "mean_tokens": mean(tokens) if total else 0.0,
            "retries": sum(r.retries for r in records),
            "retry_reasons": sorted(reasons),
        }

    def flush(self) -> Path:
        self.metrics_dir.mkdir(parents=True, exist_ok=True)
        payload = self.aggregate()
        DAILY_FILE.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        LOG.info("wrote daily metrics to %s", DAILY_FILE)
        return DAILY_FILE

    def roll_if_new_day(self) -> Optional[Path]:
        today = self._today()
        if today == self._day:
            return None
        path = self.flush()
        self.records = []
        self._day = today
        return path


RECORDER = TelemetryRecorder()


def record_task(**kwargs: Any) -> TaskTelemetry:
    return RECORDER.record(**kwargs)


def write_daily_metrics() -> Path:
    return RECORDER.flush()