"""Scheduled anomaly-detection agent.

Runs hourly over ``metrics/quality_history.jsonl`` and ``knowledge/base.jsonl``
and flags three conditions:

  1. ``duration_rise``   -- a ``task_type`` whose mean duration rises more than
                            40% over the trailing 24h window
  2. ``stale_knowledge`` -- a knowledge entry retrieved more than 20 times with
                            a below-0.6 average quality score
  3. ``zero_volume``     -- a ``task_type`` with zero volume for 3 consecutive
                            days (silent regression or dead code path)

Findings are appended to ``reports/anomalies.md`` (one Markdown section per run,
deduplicated by ``fingerprint`` within the run) and surfaced by the
``status --anomalies`` CLI subcommand.

The agent is installed as a cron entry (see ``install_cron``) and can be run
manually with ``python -m anomaly_agent agent run --window 24h``.
"""

from __future__ import annotations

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

WINDOW_HOURS = 24
DURATION_RISE_THRESHOLD = 0.40
KB_MIN_RETRIEVALS = 20
KB_QUALITY_THRESHOLD = 0.6
ZERO_VOLUME_DAYS = 3

HISTORY_PATH = Path(os.environ.get("QUALITY_HISTORY_PATH", "metrics/quality_history.jsonl"))
KB_PATH = Path(os.environ.get("KB_PATH", "knowledge/base.jsonl"))
ANOMALIES_PATH = Path(os.environ.get("ANOMALIES_PATH", "reports/anomalies.md"))
KB_TAG = "anomaly"
CRON_SCHEDULE = "0 * * * *"
CRON_COMMAND = "python -m anomaly_agent agent run --window 24h"

SEVERITY = {
    "duration_rise": "medium",
    "stale_knowledge": "medium",
    "zero_volume": "high",
}


@dataclass
class Finding:
    kind: str
    fingerprint: str
    severity: str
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
                "detected_at": self.detected_at,
                "detail": self.detail,
            },
            sort_keys=True,
        )

    def to_markdown(self) -> str:
        summary = self.detail.get("summary", "")
        return (
            f"- **{self.kind}** (`{self.severity}`) — {summary}\n"
            f"  - fingerprint: `{self.fingerprint}`\n"
            f"  - detail: `{json.dumps(self.detail, sort_keys=True)}`\n"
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
    return timedelta(hours=float(text or WINDOW_HOURS))


def _iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def _mean(values: Sequence[float]) -> float:
    return statistics.fmean(values) if values else 0.0


def _mean_duration(rows: Iterable[Mapping[str, Any]]) -> float:
    durations = [
        float(row["duration_s"])
        for row in rows
        if row.get("duration_s") is not None
    ]
    return _mean(durations)


def detect_duration_rise(
    rows: Sequence[Mapping[str, Any]], now: datetime | None = None
) -> list[Finding]:
    """Flag task types whose mean duration rose > 40% over the trailing 24h."""
    reference = now or _now()
    current_start = reference - timedelta(hours=WINDOW_HOURS)
    previous_start = current_start - timedelta(hours=WINDOW_HOURS)

    current: dict[str, list[float]] = defaultdict(list)
    previous: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        ts = _parse_ts(row.get("ts") or row.get("timestamp"))
        duration = row.get("duration_s")
        task_type = row.get("task_type")
        if ts is None or duration is None or not task_type:
            continue
        bucket = current if ts >= current_start else previous if ts >= previous_start else None
        if bucket is not None:
            bucket[str(task_type)].append(float