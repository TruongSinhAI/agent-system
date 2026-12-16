"""
Post-task knowledge-base hook.

Writes one structured entry per completed task into the knowledge base (KB)
and grows it on *every* run -- success or failure -- not only on failures.

Entry schema:
    {
        "task_id":        str,
        "task_type":      str,
        "timestamp":      str (ISO-8601, UTC),
        "inputs_hash":    str (sha256 hex of canonicalised inputs),
        "tools_invoked":  [str],
        "steps":          [str],
        "duration_ms":    int,
        "token_cost":     int,
        "output_summary": str (<= 200 chars),
        "tags":           [str],
        "seen_count":     int   # dedupe counter, incremented on repeat inputs_hash
    }

Auto-ingest schema (written after *every* completed task):
    {
        "task_id":           str,
        "prompt_hash":       str (sha256 hex of the canonicalised prompt/inputs),
        "task_type":         str,
        "tools_used":        [str],
        "duration_ms":       int,
        "token_cost":        int,
        "retry_count":       int,
        "output_signature":  str,
        "hit_count":         int,   # how many task shapes collapsed here
        "avg_duration":      int,   # running mean duration in ms
        "total_duration":    int,
        "total_token_cost":  int,
        "first_seen":        str (ISO-8601, UTC),
        "last_seen":         str (ISO-8601, UTC)
    }

Dedupe: entries are keyed by ``inputs_hash``. A repeated identical task
increments ``seen_count`` instead of appending a duplicate entry.

Auto-ingest dedupe: entries are keyed by ``prompt_hash``. Repeated task
shapes collapse into a single aggregated entry carrying ``hit_count`` and
``avg_duration`` instead of one row per run.

Automatic post-task capture (JSON lines) -- written after every *successful*
task, with no manual step: the task-completion callback below extracts
(task_type, inputs, tools_used, duration, final_output_hash) and upserts a
compact entry into ``data/kb/entries.jsonl``:

    {
        "id":             str (uuid4 hex),
        "task_signature": str (sha1 of normalised task_type + sorted tool list),
        "task_type":      str,
        "tools":          [str],
        "params":         Any (canonicalised task inputs),
        "duration_ms":    int,
        "result_hash":    str (sha256 hex of the final output),
        "created_at":     str (ISO-8601, UTC),
        "use_count":      int,
        "last_used_at":   str (ISO-8601, UTC)
    }

Capture dedupe: rows are keyed by ``task_signature``. A repeat of the same
task shape bumps ``use_count`` and refreshes ``last_used_at`` in place instead
of appending a new line.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

KB_PATH = Path(os.environ.get("KB_PATH", ".kb/entries.json"))
KB_JSONL_PATH = Path(os.environ.get("KB_JSONL_PATH", "data/kb/entries.jsonl"))
MAX_SUMMARY_LEN = 200
_LOCK = threading.RLock()

# Keys emitted by the auto-ingest hook, in schema order.
INGEST_FIELDS = (
    "task_id",
    "prompt_hash",
    "task_type",
    "tools_used",
    "duration_ms",
    "token_cost",
    "retry_count",
    "output_signature",
)

# Keys emitted by the automatic post-task capture hook, in schema order.
CAPTURE_FIELDS = (
    "id",
    "task_signature",
    "task_type",
    "tools",
    "params",
    "duration_ms",
    "result_hash",
    "created_at",
    "use_count",
    "last_used_at",
)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def inputs_hash(inputs: Any) -> str:
    """Stable sha256 over the canonicalised task inputs."""
    return hashlib.sha256(_canonical(inputs).encode("utf-8")).hexdigest()


def prompt_hash(result: Mapping[str, Any]) -> str:
    """
    Stable sha256 over the task's prompt/inputs.

    This is the dedupe key for the auto-ingest hook: two tasks that share a
    prompt shape collapse into one aggregated entry.
    """
    payload = result.get("inputs")
    if payload is None:
        payload = result.get("prompt", result.get("task_prompt"))
    return inputs_hash(payload)


def _output_signature(result: Mapping[str, Any]) -> str:
    """Short stable signature of the task's output payload."""
    payload = result.get("output", result.get("output_summary"))
    digest = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    return digest[:16]


def _clip(summary: Any) -> str:
    s = "" if summary is None else str(summary).strip()
    return s if len(s) <= MAX_SUMMARY_LEN else s[: MAX_SUMMARY_LEN - 1] + "…"


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        return [value.decode() if isinstance(value, bytes) else value]
    return [str(v) for v in value]


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------
def _load() -> Dict[str, Any]:
    if not KB_PATH.exists():
        return {"version": 1, "entries": []}
    try:
        data = json.loads(KB_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"version": 1, "entries": []}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return {"version": 1, "entries": []}
    data.setdefault("version", 1)
    return data


def _save(data: Dict