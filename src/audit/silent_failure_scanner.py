```python
#!/usr/bin/env python3
"""
silent_failure_scanner.py

Nightly scanner that re-examines completed traces from the last 24h and surfaces
"near-misses" that a binary success flag hides.

A task is marked success=True when the runner exited 0 and the final answer was
non-empty. That flag is blind to:

  (a) hidden sub-step failure   -- a sub-step retried, timed out, or returned an
                                  empty/erroneous payload whose value was later
                                  overwritten by a retry or fallback;
  (b) budget overrun            -- latency or token spend > 2x the p95 for that
                                  task type (p95 computed from a trailing window);
  (c) invalid final output      -- schema violation, empty result, or a non-zero
                                  exit code from a post-hoc verifier;
  (d) missing reusable procedure-- the same intent signature executed > 3 times in
                                  7 days with no knowledge-base (KB) hit.

Outputs
-------
  reports/silent_failures_<date>.json     nightly findings
  reports/silent_failures_weekly.md       weekly markdown digest (Sundays)
  metrics/near_miss_rate.json             near_miss_rate alongside success_rate

Usage
-----
  python silent_failure_scanner.py --traces-dir traces --state-dir .state
  python silent_failure_scanner.py --lookback-hours 24 --window-days 7
  python silent_failure_scanner.py --dry-run          # no writes
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

LOG = logging.getLogger("silent_failure_scanner")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

# Detector (b) multipliers
BUDGET_OVERRUN_FACTOR = 2.0
P95_MIN_SAMPLES = 30          # below this, fall back to global p95 / hard default

# Detector (d)
INTENT_REPEAT_THRESHOLD = 3   # "more than 3 times" -> > 3
INTENT_WINDOW_DAYS = 7

# Detector (c)
DEFAULT_VERIFIER_TIMEOUT_S = 30

# Transient sub-step statuses that indicate a hidden failure
TRANSIENT_STATUSES = {
    "retried", "retry", "timeout", "timed_out", "timedout",
    "empty", "empty_result", "error", "errored", "failed", "failure",
    "exception", "throttled", "rate_limited", "overwritten",
}

# Fields on a step that may carry a payload
PAYLOAD_KEYS = ("payload", "result", "output", "response", "value", "data")

# Error markers inside an otherwise-plausible payload
ERROR_MARKER_RE = re.compile(
    r'"(?:error|errcode|error_code|exception|traceback|status)"\s*:\s*(?:"[^"]{3,}"|\d{3,})',
    re.IGNORECASE,
)

STATUS_SCHEMA = {
    "type": "object",
    "required": ["status"],
    "properties": {
        "status": {"type": "string"},
        "steps": {"type": "array"},
        "tokens": {"type": "object"},
        "latency_ms": {"type": "number"},
    },
}


# --------------------------------------------------------------------------- #
# Findings model
# --------------------------------------------------------------------------- #

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


@dataclass
class Finding:
    task_id: str
    task_type: str
    trace_path: str
    category: str                 # hidden_step_failure | budget_overrun | invalid_output | missing_procedure
    severity: str
    summary: str
    evidence: dict = field(default_factory=dict)
    suggested_action: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["fingerprint"] = self.fingerprint()
        return d

    def fingerprint(self) -> str:
        raw = f"{self.category}|{self.task_type}|{self.summary}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# Trace loading
# --------------------------------------------------------------------------- #

def iter_traces(traces_dir: Path, since: datetime, until: datetime) -> Iterator[dict]:
    """Yield completed trace records whose completion time falls in [since, until)."""
    for path in sorted(traces_dir.rglob("*.json")):
        try:
            with path.open("r", encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("skipping unreadable trace %s: %s", path, exc)
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("state") not in (None, "completed", "complete", "done"):
            continue
        ts = parse_ts(rec.get("completed_at") or rec.get("finished_at") or rec.get("ended_at"))
        if ts is None:
            started = parse_ts(rec.get("started_at"))
            if started is None:
                continue
            ts = started
        if not (since <= ts < until):
            continue
        rec.setdefault("_path", str(path))
        yield rec


def parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v > 1e12:            # ms epoch
            v /= 1000.0
        return datetime.fromtimestamp(v, tz=timezone.utc)
    if isinstance(value, str):
        s = value.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(s, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def task_type_of(rec: dict) -> str:
    return str(rec.get("task_type") or rec.get("type") or rec.get("kind") or "unknown")


def task_id_of(rec: dict) -> str:
    return str(rec.get("task_id") or rec.get("id") or rec.get("trace_id") or rec.get("_path") or "unknown")


def steps_of(rec: dict) -> list:
    for key in ("steps", "sub_steps", "substeps", "events", "spans"):
        v = rec.get(key)
        if isinstance(v, list):
            return v
    return []


def latency_ms_of(rec: dict) -> Optional[float]:
    for key in ("latency_ms", "duration_ms", "elapsed_ms"):
        v = rec.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    start, end = parse_ts(rec.get("started_at")), parse_ts(rec.get("completed_at"))
    if start and end and end >= start:
        return (end - start).total_seconds() * 1000.0
    return None


def token_total_of(rec: dict) -> Optional[float]:
    tk = rec.get("tokens")
    if isinstance(tk, (int, float)):
        return float(tk)
    if isinstance(tk, dict):
        vals = [v for v in tk.values() if isinstance(v, (int, float))]
        if vals:
            return float(sum(vals))
    for key in ("total_tokens", "token_budget_used", "tokens_used"):
        v = rec.get(key)
        if isinstance(v, (int, float)):
            return float(v)
    return None


# --------------------------------------------------------------------------- #
# Detector (a): hidden sub-step failures
# --------------------------------------------------------------------------- #

def _payload_of(step: dict) -> Any:
    for