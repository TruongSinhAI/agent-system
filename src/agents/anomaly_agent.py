"""Daily anomaly-detection agent.

Runs once a day over ``metrics/quality_history.jsonl`` and compares today's
distribution of ``duration_ms``, token usage and ``tool_calls`` per
``task_type`` against the trailing 7-day baseline. A ``task_type`` is flagged
when any of the following holds:

  1. ``duration_p95``  -- today's p95 duration is more than 2x the baseline
  2. ``token_mean``    -- today's mean token count is more than 1.5x the baseline
  3. ``success_rate``  -- today's success rate drops below 99%

``tool_calls`` is collected for every task type as supporting context and is
never used as a trigger on its own.

Findings are written to ``reports/anomalies_YYYYMMDD.json`` (one JSON object
per flag, deduplicated by ``fingerprint`` within the run) and a single
one-line summary is emitted per flag.

The agent is installed as a daily cron entry (see ``AnomalyAgent.install_cron``)
and can be run manually with::

    python -m anomaly_agent agent run --window 7d
    python -m anomaly_agent agent run --window 7d --explain

``--explain`` prints the three worst-offending task IDs for every flagged
``task_type``. The same comparison is available on demand::

    python -m anomaly_agent check --since 7d
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

BASELINE_DAYS = 7
TODAY_WINDOW = timedelta(days=1)
LATENCY_FACTOR = 2.0
TOKEN_FACTOR = 1.5
SUCCESS_RATE_FLOOR = 0.99
P95_QUANTILE = 0.95
EXPLAIN_LIMIT = 3

HISTORY_PATH = Path(os.environ.get("QUALITY_HISTORY_PATH", "metrics/quality_history.jsonl"))
ALERTS_PATH = Path(os.environ.get("ANOMALY_ALERTS_PATH", "alerts/anomalies.jsonl"))
DAILY_REPORT_PATH = Path(os.environ.get("DAILY_REPORT_PATH", "reports/daily.md"))
REPORTS_DIR = Path(os.environ.get("ANOMALY_REPORTS_DIR", "reports"))
KB_TAG = "anomaly"
CRON_SCHEDULE = "0 0 * * *"
CRON_COMMAND = "python -m anomaly_agent agent run --window 7d"

METRICS = ("duration_ms", "tokens", "tool_calls")
SEVERITY = {
    "duration_p95": "high",
    "token_mean": "medium",
    "success_rate": "high",
}
METRIC_FIELD = {
    "duration_p95": "duration_ms",
    "token_mean": "tokens",
    "success_rate": "success",
}


@dataclass
class Finding:
    kind: str
    fingerprint: str
    severity: str
    task_type: str
    detail: dict[str, Any]
    detected_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_json(self) -> str:
        return json.dumps(
            {
                "kind": self.kind,
                "fingerprint": self.fingerprint,
                "severity": self.severity,
                "task_type": self.task_type,
                "detected_at": self.detected_at,
                "detail": self.detail,
            },
            sort_keys=True,
        )

    def summary_line(self) -> str:
        return (
            f"{self.kind} {self.task_type} "
            f"today={self.detail.get('today')} baseline={self.detail.get('baseline')}"
        )


def _fp(*parts: Any) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_window(value: Any) -> timedelta:
    text = str(value).strip().lower()
    if text.endswith("h"):
        return timedelta(hours=float(text[:-1]))
    if text.endswith("d"):
        return timedelta(days=float(text[:-1]))
    return timedelta(days=float(text or BASELINE_DAYS))


def _iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, Mapping):
                yield dict(record)


def _p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = P95_QUANTILE * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return float(ordered[low] * (1 - weight) + ordered[high] * weight)


def _mean(values: Sequence[float]) -> float:
    return statistics.fmean(values) if values else 0.0


@dataclass
class TaskStats:
    durations: list[float] = field(default_factory=list)
    tokens: list[float] = field(default_factory=list)
    tool_calls: list[float] = field(default_factory=list)
    successes: list[bool] = field(default_factory=list)
    task_ids: list[str] = field(default_factory=list)

    def add(self, record: Mapping[str, Any]) -> None:
        duration = record.get("duration_ms")
        if isinstance(duration, (int, float)):
            self.durations.append(float(duration))
        tokens = record.get("tokens")
        if isinstance(tokens, (int, float)):
            self.tokens.append(float(tokens))
        calls = record.get("tool_calls")
        if isinstance(calls, (int, float)):
            self.tool_calls.append(float(calls))
        success = record.get("success")
        if success is not None:
            self.successes.append(bool(success))
        task_id = record.get("task_id")
        if task_id:
            self.task_ids.append(str(task_id))

    @property
    def count(self) -> int:
        return len(self.durations) or len(self.tokens) or len(self.successes)

    def p95(self) -> float:
        return _p95(self.durations)

    def token_mean(self) -> float:
        return _mean(self.tokens)

    def tool_calls_mean(self) -> float:
        return _mean(self.tool_calls)

    def success_rate(self) ->