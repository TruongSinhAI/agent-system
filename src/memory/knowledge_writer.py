```python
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

Dedupe: entries are keyed by ``inputs_hash``. A repeated identical task
increments ``seen_count`` instead of appending a duplicate entry.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

KB_PATH = Path(os.environ.get("KB_PATH", ".kb/entries.json"))
MAX_SUMMARY_LEN = 200
_LOCK = threading.RLock()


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


def _clip(summary: Any) -> str:
    s = "" if summary is None else str(summary).strip()
    return s if len(s) <= MAX_SUMMARY_LEN else s[: MAX_SUMMARY_LEN - 1] + "…"


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        return [value.decode() if isinstance(value, bytes) else value]
    return [str(v) for v in value]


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


def _save(data: Dict[str, Any]) -> None:
    KB_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = KB_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=False), encoding="utf-8")
    tmp.replace(KB_PATH)


def entry_count() -> int:
    """Number of KB entries currently stored (0 on an empty KB)."""
    with _LOCK:
        return len(_load()["entries"])


# --------------------------------------------------------------------------
# the hook
# --------------------------------------------------------------------------
def record_task(result: Mapping[str, Any]) -> Dict[str, Any]:
    """
    Write (or merge) one structured entry for a completed task.

    ``result`` is the task-completion payload; recognised keys:
        task_id, task_type, inputs, tools_invoked, steps,
        duration_ms, token_cost, output_summary, tags
    """
    ihash = result.get("inputs_hash") or inputs_hash(result.get("inputs"))

    entry: Dict[str, Any] = {
        "task_id": str(result.get("task_id", "")),
        "task_type": str(result.get("task_type", "unknown")),
        "timestamp": _now(),
        "inputs_hash": ihash,
        "tools_invoked": _as_list(result.get("tools_invoked")),
        "steps": _as_list(result.get("steps")),
        "duration_ms": int(result.get("duration_ms", 0) or 0),
        "token_cost": int(result.get("token_cost", 0) or 0),
        "output_summary": _clip(result.get("output_summary")),
        "tags": _as_list(result.get("tags")),
        "seen_count": 1,
    }

    with _LOCK:
        data = _load()
        for existing in data["entries"]:
            if existing.get("inputs_hash") == ihash:
                existing["seen_count"] = int(existing.get("seen_count", 1)) + 1
                existing["last_seen"] = entry["timestamp"]
                existing["last_task_id"] = entry["task_id"]
                _save(data)
                return existing
        data["entries"].append(entry)
        _save(data)
        return entry


# --------------------------------------------------------------------------
# task completion callback
# --------------------------------------------------------------------------
def on_task_complete(result: Mapping[str, Any]) -> Dict[str, Any]:
    """
    Trigger point for the hook. Called on *every* completed task,
    successful or failed, so the KB grows on every run.
    """
    try:
        return record_task(result)
    except Exception as exc:  # never break the task pipeline
        return {"error": f"kb_hook_failed: {exc}"}


# Backwards/alias name used by the runner.
post_task_hook = on_task_complete
```