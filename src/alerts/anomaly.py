```python
#!/usr/bin/env python3
"""AnomalyWatcher -- hourly anomaly detection over recent traces.

Runs once per hour, scans the last 24h of traces, and fires an alert when any
of the following is true:

  1. p95 duration      > 2x its 7-day baseline
  2. retry rate        > 10%
  3. unknown task_type  -- a task_type with zero prior history (new/untested path)
  4. quality score     -- the 5%-sampled quality score drops below 3.5

Alerts are appended to ``alerts/anomalies.log`` and each line carries a
one-line suggested cause naming the slowest offending trace id.

Manual run:  alerts check
Scheduled:   alerts watch   (hourly loop)
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

TRACE_STORE = os.environ.get("TRACE_STORE", "traces/traces.jsonl")
ALERT_LOG = os.environ.get("ALERT_LOG", "alerts/anomalies.log")

WINDOW_HOURS = 24
BASELINE_DAYS = 7

P95_MULTIPLIER = 2.0
RETRY_RATE_MAX = 0.10
QUALITY_SAMPLE_RATE = 0.05
QUALITY_FLOOR = 3.5

HOUR_SECONDS = 3600


# --------------------------------------------------------------------------- #
# trace model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Trace:
    trace_id: str
    ts: datetime
    task_type: str
    duration_ms: float
    retried: bool
    quality: float | None = None  # present only on sampled traces

    @classmethod
    def parse(cls, raw: dict) -> "Trace":
        ts = raw.get("ts")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return cls(
            trace_id=str(raw["trace_id"]),
            ts=ts,
            task_type=str(raw.get("task_type", "unknown")),
            duration_ms=float(raw.get("duration_ms", 0.0)),
            retried=bool(raw.get("retried", False)),
            quality=raw.get("quality"),
        )


def load_traces(path: str, since: datetime) -> list[Trace]:
    out: list[Trace] = []
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                tr = Trace.parse(raw)
            except (KeyError, TypeError, ValueError):
                continue
            if tr.ts >= since:
                out.append(tr)
    return out


# --------------------------------------------------------------------------- #
# alert record
# --------------------------------------------------------------------------- #
@dataclass
class Anomaly:
    kind: str
    detail: str
    suggested_cause: str

    def line(self, now: datetime) -> str:
        return (
            f"{now.isoformat()} [{self.kind}] {self.detail} "
            f"-- suggested cause: {self.suggested_cause}"
        )


def slowest(traces: Sequence[Trace]) -> str:
    """Trace id of the slowest trace, or 'n/a' when the set is empty."""
    if not traces:
        return "n/a"
    return max(traces, key=lambda t: t.duration_ms).trace_id


# --------------------------------------------------------------------------- #
# watcher
# --------------------------------------------------------------------------- #
class AnomalyWatcher:
    def __init__(
        self,
        trace_path: str = TRACE_STORE,
        alert_path: str = ALERT_LOG,
        now: datetime | None = None,
    ) -> None:
        self.trace_path = trace_path
        self.alert_path = alert_path
        self.now = now or datetime.now(timezone.utc)

    # -- checks ---------------------------------------------------------- #
    def check_p95(self, window: Sequence[Trace], baseline: Sequence[Trace]) -> Anomaly | None:
        if not window:
            return None
        base_durations = [t.duration_ms for t in baseline]
        if len(base_durations) < 20:
            return None
        base_p95 = _p95(base_durations)
        cur_p95 = _p95([t.duration_ms for t in window])
        if cur_p95 > P95_MULTIPLIER * base_p95:
            return Anomaly(
                kind="P95_DURATION",
                detail=(
                    f"p95 {cur_p95:.0f}ms exceeds {P95_MULTIPLIER}x "
                    f"7-day baseline {base_p95:.0f}ms"
                ),
                suggested_cause=f"slowest offending trace {slowest(window)}",
            )
        return None

    def check_retry_rate(self, window: Sequence[Trace]) -> Anomaly | None:
        if not window:
            return None
        rate = sum(1 for t in window if t.retried) / len(window)
        if rate > RETRY_RATE_MAX:
            offenders = [t for t in window if t.retried]
            return Anomaly(
                kind="RETRY_RATE",
                detail=f"retry rate {rate:.1%} exceeds {RETRY_RATE_MAX:.0%}",
                suggested_cause=f"slowest offending trace {slowest(offenders)}",
            )
        return None

    def check_new_task_type(
        self, window: Sequence[Trace], baseline: Sequence[Trace]
    ) -> Anomaly | None:
        seen = {t.task_type for t in baseline}
        new_types = sorted({t.task_type for t in window} - seen)
        if not new_types:
            return None
        offenders = [t for t in window if t.task_type in new_types]
        return Anomaly(
            kind="NEW_TASK_TYPE",
            detail=f"task_type(s) with zero prior history: {', '.join(new_types)}",
            suggested_cause=f"slowest offending trace {slowest(offenders)}",
        )

    def check_quality(self, window: Sequence[Trace]) -> Anomaly | None:
        sampled = [t for t in window if t.quality is not None]
        if len(sampled) < 10:
            return None
        score = statistics.fmean(t.quality for t in sampled)
        if score < QUALITY_FLOOR:
            offenders = [t for t in sampled if t.quality < QUALITY_FLOOR]
            return Anomaly(
                kind="QUALITY_SCORE",
                detail=(
                    f"quality score {score:.2f} (5% sample, n={len(sampled)}) "
                    f"below {QUALITY_FLOOR}"
                ),
                suggested_cause=f"slowest offending trace {slowest(offenders)}",
            )
        return None

    # -- run ------------------------------------------------------------- #
    def run(self) -> list[Anomaly]:
        window_start = self.now - timedelta(hours=WINDOW_HOURS)
        baseline_start = self.now - timedelta(days=BASELINE_DAYS)

        recent = load_traces(self.trace_path, window_start)
        baseline = [
            t for t in load_traces(self.trace_path, baseline_start) if t.ts < window_start
        ]

        anomalies: list[Anomaly] = []
        for check in (
            lambda: self.check_p95(recent, baseline),
            lambda: self.check_retry_rate(recent),
            lambda: self.check_new_task_type(recent, baseline),
            lambda: self.check_quality(recent),
        ):
            found = check()
            if found is not None:
                anomalies.append(found)

        if anomalies:
            self._emit(anomalies)
        return anomalies

    def _emit(self, anomalies: Sequence[Anomaly]) -> None:
        os.makedirs(os.path.dirname(self.alert_path) or ".", exist_ok=True)
        with open(self.alert_path, "a",