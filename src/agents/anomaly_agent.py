"""Daily anomaly-detection agent.

Runs once a day over ``metrics/quality_history.jsonl`` and compares today's
distribution of ``duration_ms``, token usage and ``tool_calls`` per
``task_type`` against the trailing 7-day baseline. A ``task_type`` is flagged
when either of the following holds:

  1. ``duration_p95`` -- today's p95 duration is more than 1.5x the baseline
  2. ``token_mean``   -- today's mean token count is more than 1.5x the baseline

``tool_calls`` is collected for every task type as supporting context and is
never used as a trigger on its own.

Findings are appended to ``alerts/anomalies.jsonl`` (one JSON object per line,
deduplicated by ``fingerprint`` within the run) and a single one-line summary is
appended to the daily report at ``reports/daily.md``.

The agent is installed as a daily cron entry (see ``AnomalyAgent.install_cron``)
and can be run manually with::

    python -m anomaly_agent agent run --window 7d
    python -m anomaly_agent agent run --window 7d --explain

``--explain`` prints the three worst-offending task IDs for every flagged
``task_type``.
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
EXCEED_FACTOR = 1.5
P95_QUANTILE = 0.95
EXPLAIN_LIMIT = 3

HISTORY_PATH = Path(os.environ.get("QUALITY_HISTORY_PATH", "metrics/quality_history.jsonl"))
ALERTS_PATH = Path(os.environ.get("ANOMALY_ALERTS_PATH", "alerts/anomalies.jsonl"))
DAILY_REPORT_PATH = Path(os.environ.get("DAILY_REPORT_PATH", "reports/daily.md"))
KB_TAG = "anomaly"
CRON_SCHEDULE = "0 0 * * *"
CRON_COMMAND = "python -m anomaly_agent agent run --window 7d"

METRICS = ("duration_ms", "tokens", "tool_calls")
SEVERITY = {
    "duration_p95": "high",
    "token_mean": "medium",
}
METRIC_FIELD = {
    "duration_p95": "duration_ms",
    "token_mean": "tokens",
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
            line =