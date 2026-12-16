```python
"""Automatic knowledge-base ingestion pipeline.

Runs at the end of every task. Each task emits one staging record to
``data/kb/staging.jsonl``. A nightly batch job dedupes those records by
normalized task_type + tool signature and promotes any group that reached
``PROMOTION_THRESHOLD`` occurrences into the KB store.

The pipeline is wired into the task runner's post-hook. Staging only
accumulates while the hook is enabled; disabling the hook is the only way
zero entries accumulate.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_DIR = Path(os.environ.get("KB_DIR", "data/kb"))
STAGING_PATH = KB_DIR / "staging.jsonl"
KB_STORE_PATH = KB_DIR / "kb.json"
DEDUPE_LOG_PATH = KB_DIR / "dedupe.log"

PROMOTION_THRESHOLD = 3          # n >= 3 occurrences promotes an entry
STAGING_MAX_BYTES = 64 * 1024 * 1024
STAGING_ROTATE_SUFFIX = ".rotated.jsonl"

# Fields of a staging record, in emission order.
STAGING_FIELDS = (
    "task_type",
    "input_signature",
    "tool_calls",
    "params",
    "duration_ms",
    "outcome",
)

# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------

_NUMERIC = re.compile(r"\b\d+(\.\d+)?\b")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)
_UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_WS = re.compile(r"\s+")


def normalize_token(value: Any) -> str:
    """Collapse a free-form token to its structural form."""
    text = str(value).strip().lower()
    text = _UUID.sub("<id>", text)
    text = _HEX.sub("<hex>", text)
    text = _NUMERIC.sub("<n>", text)
    return _WS.sub(" ", text)


def normalize_task_type(task_type: Any) -> str:
    """Normalize a task_type to its canonical grouping key."""
    text = str(task_type or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    return _WS.sub("_", text).strip("_") or "unknown"


def normalize_tool_signature(tool_calls: Sequence[Mapping[str, Any]]) -> str:
    """Normalize an ordered tool-call list into a stable signature.

    Each call contributes ``tool_name@normalized_args``. Order is preserved
    because order is part of the pattern.
    """
    parts: List[str] = []
    for call in tool_calls or ():
        name = normalize_token(call.get("tool") or call.get("name") or "")
        args = call.get("args") or call.get("params") or {}
        arg_part = ",".join(
            f"{normalize_token(k)}={normalize_token(v)}" for k, v in sorted(args.items())
        )
        parts.append(f"{name or '<unnamed>'}({arg_part})")
    return "->".join(parts)


def tool_signature_from_calls(tool_calls: Sequence[str]) -> str:
    """Normalize a bare list of tool names into a signature."""
    return "->".join(normalize_token(t) for t in tool_calls or ())


def dedupe_key(task_type: Any, tool_signature: str) -> str:
    """Grouping key: normalized task_type + normalized tool signature."""
    return f"{normalize_task_type(task_type)}::{tool_signature or '<no-tools>'}"


def input_signature(params: Mapping[str, Any]) -> str:
    """Stable signature of the task's input payload."""
    blob = json.dumps(params or {}, sort_keys=True, default=str)
    return uuid.uuid5(uuid.NAMESPACE_URL, blob).hex[:16]


# --------------------------------------------------------------------------
# Staging
# --------------------------------------------------------------------------


@dataclass
class StagingRecord:
    task_type: str
    input_signature: str
    tool_calls: List[Dict[str, Any]]
    params: Dict[str, Any]
    duration_ms: float
    outcome: str
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_json(self) -> str:
        payload = {
            "task_type": self.task_type,
            "input_signature": self.input_signature,
            "tool_calls": self.tool_calls,
            "params": self.params,
            "duration_ms": self.duration_ms,
            "outcome": self.outcome,
            "ts": self.ts,
        }
        return json.dumps(payload, sort_keys=True, default=str)


def _ensure_kb_dir() -> None:
    KB_DIR.mkdir(parents=True, exist_ok=True)


def _rotate_if_oversized() -> None:
    if not STAGING_PATH.exists():
        return
    if STAGING_PATH.stat().st_size < STAGING_MAX_BYTES:
        return
    rotated = KB_DIR / (STAGING_PATH.name + STAGING_ROTATE_SUFFIX)
    STAGING_PATH.replace(rotated)


def append_staging(record: StagingRecord) -> Path:
    """Append one record to the staging file."""
    _ensure_kb_dir()
    _rotate_if_oversized()
    with STAGING_PATH.open("a", encoding="utf-8") as fh:
        fh.write(record.to_json() + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return STAGING_PATH


def read_staging() -> List[Dict[str, Any]]:
    if not STAGING_PATH.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with STAGING_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def clear_staging() -> None:
    if STAGING_PATH.exists():
        STAGING_PATH.unlink()


# --------------------------------------------------------------------------
# KB store
# --------------------------------------------------------------------------


@dataclass
class KBEntry:
    key: str
    pattern: str
    avg_duration_ms: float
    success_count: int
    confidence: float

    def to_json(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "pattern": self.pattern,
            "avg_duration_ms": self.avg_duration_ms,
            "success_count": self.success_count,
            "confidence": self.confidence,
        }

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> "KBEntry":
        return cls(
            key=str(payload["key"]),
            pattern=str(payload["pattern"]),
            avg_duration_ms=float(payload["avg_duration_ms"]),
            success_count=int(payload["success_count"]),
            confidence=float(payload["confidence"]),
        )


def load_kb() -> Dict[str, KBEntry]:
    if not KB_STORE_PATH.exists():
        return {}
    try:
        raw = json.loads(KB_STORE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return {k: KBEntry.from_json(v) for k, v in raw.get("entries", {}).items()}


def save_kb(entries: Mapping[str, KBEntry]) -> None:
    _ensure_kb_dir()
    payload = {"entries": {