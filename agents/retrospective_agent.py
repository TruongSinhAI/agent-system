```python
#!/usr/bin/env python3
"""Nightly retrospective agent.

Usage:
    retro run --window 24h
    retro run --window 24h --apply

Pipeline:
  1. Load tasks completed inside the window and cluster them by task_signature.
  2. For every cluster with >= 3 occurrences, draft a reusable knowledge-base
     entry carrying the winning prompt/parameter set and the observed latency.
  3. Pull near-miss records from telemetry/outcomes.py and draft 'pitfall'
     entries for them.
  4. Append all drafts to knowledge/inbox.jsonl for human approval.
  5. Emit a 5-line digest to the log.

`--apply` additionally auto-accepts any draft whose confidence >= 0.9, moving
it straight into knowledge/accepted.jsonl and removing it from the inbox queue.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

LOG = logging.getLogger("retro")

ROOT = os.path.dirname(os.path.abspath(__file__))
KNOWLEDGE_DIR = os.path.join(ROOT, "knowledge")
INBOX_PATH = os.path.join(KNOWLEDGE_DIR, "inbox.jsonl")
ACCEPTED_PATH = os.path.join(KNOWLEDGE_DIR, "accepted.jsonl")

MIN_CLUSTER_OCCURRENCES = 3
AUTO_ACCEPT_CONFIDENCE = 0.9
DIGEST_LINES = 5


# --------------------------------------------------------------------------
# window parsing
# --------------------------------------------------------------------------

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as '24h', '30m', '7d' or a bare number of hours."""
    spec = (spec or "").strip().lower()
    if not spec:
        return timedelta(hours=24)
    if spec[-1] in _UNITS:
        try:
            amount = float(spec[:-1])
        except ValueError:
            raise ValueError(f"unparsable window spec: {spec!r}")
        return timedelta(seconds=amount * _UNITS[spec[-1]])
    try:
        return timedelta(hours=float(spec))
    except ValueError:
        raise ValueError(f"unparsable window spec: {spec!r}")


# --------------------------------------------------------------------------
# draft model
# --------------------------------------------------------------------------


@dataclass
class Draft:
    kind: str                      # "reusable" | "pitfall"
    task_signature: str
    title: str
    body: Dict[str, Any]
    confidence: float
    occurrences: int = 0
    origin: str = "retro"
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_record(self) -> Dict[str, Any]:
        return {
            "id": f"{self.kind}:{self.task_signature}:{abs(hash(self.title)) % 10**12}",
            "kind": self.kind,
            "task_signature": self.task_signature,
            "title": self.title,
            "body": self.body,
            "confidence": round(self.confidence, 4),
            "occurrences": self.occurrences,
            "origin": self.origin,
            "status": "pending",
            "created_at": self.created_at,
        }


# --------------------------------------------------------------------------
# data access (thin, defensive wrappers)
# --------------------------------------------------------------------------


def _load_jsonl(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                LOG.warning("skipping malformed line %d in %s: %s", lineno, path, exc)
    return rows


def _append_jsonl(path: str, records: Iterable[Dict[str, Any]]) -> int:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    count = 0
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
            count += 1
    return count


def load_completed_tasks(window: timedelta, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Completed tasks inside the window, newest last."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - window
    tasks: List[Dict[str, Any]] = []
    for path in (os.path.join(ROOT, "tasks", "completed.jsonl"),
                 os.path.join(ROOT, "state", "tasks.jsonl")):
        for row in _load_jsonl(path):
            if row.get("status") not in (None, "completed", "done", "success"):
                continue
            ts = _parse_ts(row.get("completed_at") or row.get("finished_at") or row.get("ts"))
            if ts is None or ts < cutoff or ts > now:
                continue
            tasks.append(row)
    return tasks


def load_near_misses(window: timedelta, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Near-miss records from telemetry/outcomes.py, falling back to the log file."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - window
    try:  # preferred: the telemetry module itself
        from telemetry import outcomes  # type: ignore

        getter = getattr(outcomes, "near_misses", None) or getattr(outcomes, "load_near_misses", None)
        if callable(getter):
            return [r for r in getter(window=window) if _in_window(r, cutoff, now)]
    except Exception as exc:  # pragma: no cover - module optional
        LOG.debug("telemetry.outcomes unavailable (%s); reading raw log", exc)

    rows: List[Dict[str, Any]] = []
    for path in (os.path.join(ROOT, "telemetry", "outcomes.jsonl"),
                 os.path.join(ROOT, "logs", "outcomes.jsonl")):
        for row in _load_jsonl(path):
            if row.get("outcome") not in (None, "near_miss", "partial"):
                continue
            if _in_window(row, cutoff, now):
                rows.append(row)
    return rows


def _in_window(row: Dict[str, Any], cutoff: datetime, now: datetime) -> bool:
    ts = _parse_ts(row.get("ts") or row.get("recorded_at"))
    return ts is not None and cutoff <= ts <= now


def _parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# clustering
# --------------------------------------------------------------------------


def cluster_by_signature(tasks: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    clusters: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for task in tasks:
        sig