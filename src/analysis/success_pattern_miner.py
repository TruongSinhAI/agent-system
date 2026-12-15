"""
kb.mine — mine aggregated KB entries for reusable "playbook" candidates.

CLI
---
    kb mine --since 7d --min-count 5

Scans aggregated KB entries, groups them by ``task_type`` and by the
normalized tool sequence that was executed, and emits a candidate playbook
rule for every pattern that occurred at least ``--min-count`` times with a
100% success rate.  Results are ranked and written to
``proposals/playbooks.json`` for human or automatic approval into the
prompt/rules layer.

Example emitted rule::

    {
      "id": "pb-csv-clean-load-strip-whitespace-coerce-dtypes-validate-row-count",
      "task_type": "csv-clean",
      "sequence": ["load", "strip_whitespace", "coerce_dtypes", "validate_row_count"],
      "procedure": "for CSV-clean tasks, always: load -> strip whitespace -> coerce dtypes -> validate row count",
      "support": 12,
      "success_rate": 1.0,
      "status": "proposed"
    }
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_KB_PATHS = (
    "kb/entries.json",
    "kb/aggregated.json",
    ".kb/entries.jsonl",
    "kb/entries.jsonl",
)
DEFAULT_OUT_PATH = "proposals/playbooks.json"
DEFAULT_SCHEMA_VERSION = 1

# --------------------------------------------------------------------------
# time handling
# --------------------------------------------------------------------------

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


def parse_since(spec: str, now: Optional[datetime] = None) -> datetime:
    """Parse a relative window such as ``7d``, ``24h``, ``30m``, ``2w``.

    Also accepts an absolute ISO-8601 timestamp, in which case that instant
    is returned unchanged and used as the lower bound.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    spec = (spec or "").strip()
    if not spec:
        return now - timedelta(days=7)
    m = _DURATION_RE.match(spec)
    if m:
        amount = float(m.group(1))
        return now - timedelta(seconds=amount * _UNIT_SECONDS[m.group(2).lower()])
    try:
        parsed = datetime.fromisoformat(spec.replace("Z", "+00:00"))
    except ValueError as exc:  # pragma: no cover - defensive
        raise SystemExit(f"kb mine: cannot parse --since {spec!r}: {exc}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    return None


# --------------------------------------------------------------------------
# entry loading / normalization
# --------------------------------------------------------------------------

_TASK_TYPE_KEYS = ("task_type", "task", "kind", "category", "intent")
_SEQUENCE_KEYS = ("tool_sequence", "tools", "steps", "actions", "trace")
_TS_KEYS = ("ts", "timestamp", "created_at", "at", "time", "date")
_ID_KEYS = ("id", "entry_id", "uid", "key")
_SUCCESS_KEYS = ("success", "ok", "succeeded", "status", "result")
_SUMMARY_KEYS = ("summary", "title", "name", "description")


@dataclass
class Entry:
    ts: Optional[datetime]
    task_type: str
    sequence: Tuple[str, ...]
    success: bool
    entry_id: str = ""
    summary: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


def _pick(d: Dict[str, Any], keys: Sequence[str]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def _norm_token(tok: Any) -> Optional[str]:
    if tok is None:
        return None
    s = str(tok).strip().lower()
    if not s:
        return None
    s = re.sub(r"[\s\-]+", "_", s)
    s = re.sub(r"[^a-z0-9_.]", "", s)
    return s or None


def normalize_sequence(value: Any) -> Tuple[str, ...]:
    """Normalize a tool trace into a canonical, de-duplicated-adjacent tuple."""
    if value is None:
        return ()
    if isinstance(value, str):
        parts = re.split(r"\s*(?:->|=>|>>|\||,|;)\s*", value)
    elif isinstance(value, dict):
        parts = list(value.get("steps") or value.get("tools") or [])
    else:
        parts = list(value)
    out: List[str] = []
    for p in parts:
        if isinstance(p, dict):
            p = _pick(p, ("tool", "name", "step", "action", "op"))
        tok = _norm_token(p)
        if tok and (not out or out[-1] != tok):
            out.append(tok)
    return tuple(out)


def _norm_success(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "ok", "success", "succeeded", "pass", "passed"}
    return False


def coerce_entry(obj: Dict[str, Any]) -> Optional[Entry]:
    if not isinstance(obj, dict):
        return None
    task_type = _norm_token(_pick(obj, _TASK_TYPE_KEYS)) or "unknown"
    sequence = normalize_sequence(_pick(obj, _SEQUENCE_KEYS))
    if not sequence:
        return None
    return Entry(
        ts=parse_ts(_pick(obj, _TS_KEYS)),
       