```python
"""kb — knowledge-base CLI.

Implements the `kb seed` command, which ingests the last 30 days of task
execution logs and distills them into structured knowledge-base entries.

Entry schema:
    {
        "task_pattern": str,
        "tool_sequence": [str, ...],
        "preconditions": [str, ...],
        "observed_result": str,
        "confidence": float,          # 0.0 .. 1.0
        "source_task_ids": [str, ...],
        # bookkeeping (stable across re-runs)
        "pattern_hash": str,
        "created_at": str,            # ISO-8601, preserved on update
        "updated_at": str,            # ISO-8601, bumped on update
        "revision": int,              # incremented on update
        "occurrences": int
    }

Idempotency: entries are keyed by `pattern_hash`. Re-running `kb seed`
never creates duplicates; it only updates existing entries (merging source
task ids, recomputing confidence, bumping `updated_at`/`revision`) and
rewrites the manifest deterministically.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

WINDOW_DAYS = 30
ENTRIES_DIR = Path("knowledge/entries")
INDEX_PATH = Path("knowledge/index.json")
DEFAULT_LOG_GLOB = "logs/tasks/*.jsonl"

SCHEMA_FIELDS = (
    "task_pattern",
    "tool_sequence",
    "preconditions",
    "observed_result",
    "confidence",
    "source_task_ids",
)

# --------------------------------------------------------------------------
# time helpers
# --------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# --------------------------------------------------------------------------
# log ingestion
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    inputs: Dict[str, Any]
    tool_sequence: List[str]
    artifacts: List[str]
    duration_s: float
    timestamp: Optional[datetime]
    status: str = "unknown"
    raw: Dict[str, Any] = field(default_factory=dict)


def _read_log_files(paths: Iterable[Path]) -> Iterable[Dict[str, Any]]:
    for path in paths:
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj


def _coerce_tools(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [str(value.get("tool") or value.get("name") or "")]
    out: List[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            name = item.get("tool") or item.get("name") or item.get("step")
            if name:
                out.append(str(name))
    return out


def _coerce_artifacts(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [str(value.get("path") or value.get("uri") or "")]
    out: List[str] = []
    for item in value:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            p = item.get("path") or item.get("uri") or item.get("artifact")
            if p:
                out.append(str(p))
    return out


def load_records(log_paths: Sequence[Path], since: datetime) -> List[TaskRecord]:
    records: List[TaskRecord] = []
    for obj in _read_log_files(log_paths):
        ts = _parse_ts(
            obj.get("timestamp")
            or obj.get("ts")
            or obj.get("started_at")
            or obj.get("created_at")
        )
        if ts is not None and ts < since:
            continue
        task_id = str(
            obj.get("task_id") or obj.get("id") or obj.get("run_id") or ""
        ).strip()
        task_type = str(obj.get("task_type") or obj.get("type") or "unknown").strip()
        duration = obj.get("duration_s")
        if duration is None:
            duration = obj.get("duration") or obj.get("duration_ms")
        try:
            duration_s = float(duration or 0.0)
        except (TypeError, ValueError):
            duration_s = 0.0
        if obj.get("duration_ms") is not None and obj.get("duration_s") is None:
            duration_s = duration_s / 1000.0
        records.append(
            TaskRecord(
                task_id=task_id,
                task_type=task_type or "unknown",
                inputs=obj.get("inputs") if isinstance(obj.get("inputs"), dict) else {},
                tool_sequence=_coerce_tools(
                    obj.get("tool_sequence") or obj.get("tools") or obj.get("steps")
                ),
                artifacts=_coerce_artifacts(
                    obj.get("output_artifacts") or obj.get("artifacts") or obj.get("outputs")
                ),
                duration_s=duration_s,
                timestamp=ts,
                status=str(obj.get("status") or "unknown"),
                raw=obj,
            )
        )
    return records


# --------------------------------------------------------------------------
# distillation
# --------------------------------------------------------------------------

_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


def _slug(value: str) -> str:
    return _NORMALIZE_RE.sub("-", value.lower()).strip("-")


def _input_keys(inputs: Dict[str, Any]) -> List[str]:
    return sorted(str(k) for k in inputs.keys())


def pattern_hash(task_type: str, tools: Sequence[str], input_keys: Sequence[str]) -> str:
    payload = json.dumps