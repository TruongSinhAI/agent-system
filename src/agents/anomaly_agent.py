"""Silent-failure detector.

Runs hourly over the trailing 24h window of traces and flags five classes of
silent failure:

  1. ``retry``            -- tasks with ``attempts > 1``
  2. ``latency_spike``    -- task latency > 3x the rolling median for its
                             ``task_signature``
  3. ``tool_loop``        -- the same tool called > 5 times within one trace
  4. ``empty_success``    -- a step reported ``success`` but produced an empty
                             output payload
  5. ``automation_candidate`` -- a ``task_signature`` recurring > 10x/day

Findings are appended to ``data/anomalies.jsonl`` (one JSON object per line,
deduplicated by ``fingerprint`` within the run) and exposed to the dashboard
via ``load_findings`` / ``dashboard_payload``.

A scheduled agent (``agent run anomaly --window 24h``) additionally compares
the current window against a 7-day rolling baseline on four axes: task-type mix
shift, p95 latency drift, retry-rate increase, and tool-call-count increase.
Any breach is written to the KB tagged ``anomaly``, summarised on one line, and
appended to ``reports/anomalies.log``. The agent is installed as a cron entry
(see ``install_cron``).
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import subprocess
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

WINDOW_HOURS = 24
RETRY_ATTEMPT_THRESHOLD = 1
LATENCY_MULTIPLIER = 3.0
TOOL_REPEAT_THRESHOLD = 5
AUTOMATION_MIN_PER_DAY = 10

BASELINE_DAYS = 7
MIX_SHIFT_THRESHOLD = 0.15
LATENCY_DRIFT_THRESHOLD = 25.0
RETRY_RATE_DELTA = 0.05
TOOL_CALL_DELTA = 0.25

ANOMALIES_PATH = Path(os.environ.get("ANOMALIES_PATH", "data/anomalies.jsonl"))
TRACES_PATH = Path(os.environ.get("TRACES_PATH", "data/traces.jsonl"))
KB_PATH = Path(os.environ.get("KB_PATH", "data/kb.jsonl"))
ANOMALY_LOG_PATH = Path(os.environ.get("ANOMALY_LOG_PATH", "reports/anomalies.log"))
KB_TAG = "anomaly"
CRON_SCHEDULE = "0 * * * *"
CRON_COMMAND = "python -m silent_failure_agent agent run anomaly --window 24h"

SEVERITY = {
    "retry": "low",
    "latency_spike": "medium",
    "tool_loop": "high",
    "empty_success": "high",
    "automation_candidate": "low",
    "mix_shift": "medium",
    "latency_drift": "medium",
    "retry_rate": "medium",
    "tool_call_increase": "high",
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
    text