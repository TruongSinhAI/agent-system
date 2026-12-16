```python
"""Post-task hook: records a structured JSON entry for EVERY completed task.

Wired into the existing task-completion path as a non-blocking append.
Every completed task (success or failure) yields an entry in knowledge/entries/.

Entry shape:
    {
      "task_id": str,
      "timestamp": str (ISO-8601 UTC),
      "task_type": str,
      "normalized_intent": str,
      "tools_called": [str, ...],
      "tool_params": {...},
      "retries": int,
      "duration_ms": int,
      "token_cost": int,
      "output_hash": str,
      "dedupe_key": str,          # hash(normalized_intent + tools_called)
      "count": int                # incremented for repeated task shapes
    }
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

ENTRIES_DIR = Path(os.environ.get("KNOWLEDGE_ENTRIES_DIR", "knowledge/entries"))
INDEX_PATH = ENTRIES_DIR / "_index.json"

_MAX_INDEX_ENTRIES = 5000

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="post-task-hook")
_lock = threading.Lock()
_index: Optional[Dict[str, str]] = None
_index_loaded = False


# --------------------------------------------------------------------------- #
# normalization
# --------------------------------------------------------------------------- #

_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")


def normalize_intent(intent: str) -> str:
    """Collapse an intent to a stable, comparable form for dedupe keying."""
    if not intent:
        return ""
    text = _PUNCT_RE.sub(" ", intent.lower())
    text = _WS_RE.sub(" ", text).strip()
    return text


def compute_dedupe_key(normalized_intent: str, tools_called: Iterable[str]) -> str:
    """dedupe key = hash(normalized_intent + tools_called)."""
    tools = sorted({str(t) for t in (tools_called or [])})
    payload = "\u0001".join([normalized_intent or ""] + tools)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def compute_output_hash(output: Any) -> str:
    try:
        blob = json.dumps(output, sort_keys=True, default=str)
    except (TypeError, ValueError):
        blob = repr(output)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


# --------------------------------------------------------------------------- #
# index (dedupe_key -> entry path)
# --------------------------------------------------------------------------- #

def _load_index() -> Dict[str, str]:
    global _index, _index_loaded
    if _index_loaded:
        return _index or {}
    _index_loaded = True
    try:
        with INDEX_PATH.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        _index = data.get("entries", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        _index = {}
    return _index


def _save_index() -> None:
    ENTRIES_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "entries": _index or {}}
    fd, tmp = tempfile.mkstemp(dir=str(ENTRIES_DIR), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, INDEX_PATH)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _entry_filename(dedupe_key: str, task_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(task_id or "task"))[:64] or "task"
    return f"{dedupe_key}__{safe}.json"


# --------------------------------------------------------------------------- #
# hook
# --------------------------------------------------------------------------- #

def record_task(
    *,
    task_id: str,
    task_type: str,
    normalized_intent: str,
    tools_called: List[str],
    tool_params: Optional[Mapping[str, Any]] = None,
    retries: int = 0,
    duration_ms: int = 0,
    token_cost: int = 0,
    output: Any = None,
    output_hash: Optional[str] = None,
    raw_intent: Optional[str] = None,
) -> Dict[str, Any]:
    """Build (and return) the entry for a completed task.

    Does not touch disk; see `on_task_complete` for the non-blocking append.
    """
    intent = normalize_intent(raw_intent if raw_intent is not None else normalized_intent)
    tools = [str(t) for t in (tools_called or [])]
    dedupe_key = compute_dedupe_key(intent, tools)

    return {
        "task_id": str(task_id),
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "task_type": str(task_type),
        "normalized_intent": intent,
        "tools_called": tools,
        "tool_params": dict(tool_params or {}),
        "retries": int(retries),
        "duration_ms": int(duration_ms),
        "token_cost": int(token_cost),
        "output_hash": output_hash or compute_output_hash(output),
        "dedupe_key": dedupe_key,
        "count": 1,
    }


def _append_entry(entry: Dict[str, Any]) -> None:
    """Write or merge the entry. Repeated task shapes bump `count`."""
    with _lock:
        index = _load_index()
        dedupe_key = entry["dedupe_key"]
        existing_rel = index.get(dedupe_key)
        path = ENTRIES_DIR / (existing_rel or _entry_filename(dedupe_key, entry["task_id"]))

        if existing_rel and path.exists():
            try:
                with path.open("r+", encoding="utf-8") as fh:
                    stored = json.load(fh)
                stored["count"] = int(stored.get("count", 1)) + 1
                stored["last_task_id"] = entry["task_id"]
                stored["last_timestamp"] = entry["timestamp"]
                stored["last_output_hash"] = entry["output_hash"]
                stored["last_duration_ms"] = entry["duration_ms"]
                stored["last_token_cost"] = entry["token_cost"]
                stored["last_retries"] = entry["retries"]
                fh.seek(0)
                fh.write(json.dumps(stored, sort_keys=True))
                fh.truncate()
                fh.flush()
                os.fsync(fh.fileno())
            except (OSError, ValueError):
                # fall through: write a fresh row rather than lose the task
                path = ENTRIES_DIR / _entry_filename(dedupe_key, entry["task_id"])
                entry["count"] = 1
                _write_new(path, entry)
        else:
            entry["count"] = 1
            _write_new(path, entry)

        index[dedupe_key] = path.name
        if len(index) > _MAX_INDEX_ENTRIES:
            for stale in list(index)[: len(index) - _MAX_INDEX_ENTRIES]:
                index.pop(stale, None)
        _save_index()


def _write_new(path: Path, entry: Dict[str, Any]) -> None:
   