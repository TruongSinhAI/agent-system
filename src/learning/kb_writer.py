"""
Automatic post-task knowledge-base capture.

Every completed task is written to a structured KB entry so the knowledge base
grows from 0 entries with no manual curation. Entries are keyed by
(prompt_hash, tool_signature); a repeat hit increments `reuse_count` instead of
appending a new row.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

KB_PATH = os.environ.get("KB_PATH", ".kb/tasks.jsonl")
_LOCK = threading.RLock()


def _hash(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def prompt_hash(prompt: str) -> str:
    return _hash(prompt.strip().lower())


def tool_signature(tool_calls: Iterable[Dict[str, Any]]) -> str:
    """Order-sensitive signature of the tool names + normalized params."""
    sig = []
    for call in tool_calls or []:
        sig.append(
            {
                "tool": call.get("tool") or call.get("name"),
                "params": call.get("params") or call.get("args") or {},
            }
        )
    return _hash(sig)


def _now_ms() -> int:
    return int(time.time() * 1000)


class KnowledgeBase:
    """Append-only JSONL store with an in-memory index for dedup."""

    def __init__(self, path: str = KB_PATH) -> None:
        self.path = path
        self._index: Dict[str, int] = {}
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh):
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = entry.get("key")
                if key:
                    self._index[key] = line_no

    def _append(self, entry: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True, default=str) + "\n")

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        self._load()
        idx = self._index.get(key)
        if idx is None:
            return None
        with open(self.path, "r", encoding="utf-8") as fh:
            for line_no, line in enumerate(fh):
                if line_no == idx:
                    try:
                        return json.loads(line)
                    except json.JSONDecodeError:
                        return None
        return None

    def upsert(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Cap at 1 entry per key: append on miss, bump reuse_count on hit."""
        with _LOCK:
            self._load()
            key = entry["key"]
            existing = self.get(key)
            if existing is None:
                entry["reuse_count"] = 1
                entry["last_success_ts"] = entry["ts"]
                self._append(entry)
                self._index[key] = self._index.get(key, -1) + 1
                return entry
            existing["reuse_count"] = int(existing.get("reuse_count", 1)) + 1
            existing["last_success_ts"] = entry["ts"]
            existing["latency_ms"] = entry["latency_ms"]
            existing["tokens"] = entry["tokens"]
            self._rewrite(key, existing)
            return existing

    def _rewrite(self, key: str, entry: Dict[str, Any]) -> None:
        tmp = self.path + ".tmp"
        with open(self.path, "r", encoding="utf-8") as src, open(
            tmp, "w", encoding="utf-8"
        ) as dst:
            for line in src:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    dst.write(line + "\n")
                    continue
                dst.write(json.dumps(row if row.get("key") != key else entry,
                                    sort_keys=True, default=str) + "\n")
        os.replace(tmp, self.path)


KB = KnowledgeBase()


def capture_task_result(
    *,
    task_id: str,
    task_type: str,
    prompt: str,
    tool_calls: Optional[List[Dict[str, Any]]] = None,
    params: Optional[Dict[str, Any]] = None,
    outcome: str = "success",
    latency_ms: int = 0,
    tokens: int = 0,
) -> Dict[str, Any]:
    """Build the structured entry and dedup it into the KB."""
    ph = prompt_hash(prompt)
    sig = tool_signature(tool_calls or [])
    entry = {
        "key": f"{ph}:{sig}",
        "task_id": task_id,
        "task_type": task_type,
        "prompt_hash": ph,
        "tool_signature": sig,
        "tool_calls": tool_calls or [],
        "params": params or {},
        "outcome": outcome,
        "latency_ms": latency_ms,
        "tokens": tokens,
        "reuse_count": 1,
        "ts": _now_ms(),
    }
    return KB.upsert(entry)


def task_completion_callback(event: Dict[str, Any]) -> Dict[str, Any]:
    """Hook wired into the task-completion callback.

    Accepts either a flat event dict or a task object with nested fields.
    """
    task = event.get("task", event)
    return capture_task_result(
        task_id=task.get("task_id") or task.get("id") or "",
        task_type=task.get("task_type") or task.get("type") or "unknown",
        prompt=task.get("prompt") or task.get("input") or "",
        tool_calls=task.get("tool_calls") or task.get("calls") or [],
        params=task.get("params") or task.get("args") or {},
        outcome=task.get("outcome") or task.get("status") or "success",
        latency_ms=int(task.get("latency_ms") or task.get("duration_ms") or 0),
        tokens=int(task.get("tokens") or task.get("token_count") or 0),
    )


def register(kb: Optional[KnowledgeBase] = None) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    """Register the capture hook on the task runner's completion bus."""
    global KB
    if kb is not None:
        KB = kb
    try:
        from task_runner import on_task_complete  # type: ignore
    except ImportError:
        on_task_complete = None
    if callable(on_task_complete):
        on_task_complete(task_completion_callback)
    return task_completion_callback