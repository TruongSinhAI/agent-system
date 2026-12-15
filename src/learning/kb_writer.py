"""
Automatic post-task knowledge-base capture.

Every completed task is written to a structured KB entry so the knowledge base
grows from 0 entries with no manual curation. Entries are keyed by
(prompt_hash, tool_signature); a repeat hit increments `reuse_count` instead of
appending a new row.

`KBWriter` is the post-task hook that materializes those entries from successful
runs. It normalizes each run into a trigger signature (verb + object + tool set),
dedupes on the trigger hash, merges steps on collision, and caps the store at
500 entries with LRU eviction scored by hit_count * recency_weight.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

KB_PATH = os.environ.get("KB_PATH", ".kb/tasks.jsonl")
KBWRITER_PATH = os.environ.get("KBWRITER_PATH", ".kb/entries.jsonl")
KBWRITER_MAX_ENTRIES = int(os.environ.get("KBWRITER_MAX_ENTRIES", "500"))
_LOCK = threading.RLock()

KB_KINDS = ("procedure", "tool_recipe", "prompt_snippet", "env_fact")

_REDACT_KEYS = {
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "auth",
    "cookie",
    "session",
    "credential",
    "private_key",
    "signature",
}

_REDACTED = "<redacted>"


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


def _redact(value: Any, key: Optional[str] = None) -> Any:
    """Strip secret-looking values and long literals so steps stay reusable."""
    if key is not None and key.lower() in _REDACT_KEYS:
        return _REDACTED
    if isinstance(value, dict):
        return {k: _redact(v, k) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str):
        if len(value) > 120:
            return value[:120] + _REDACTED
        return value
    return value


def _verb_object(prompt: str) -> Tuple[str, str]:
    """Cheap heuristic split of a prompt into (verb, object)."""
    text = " ".join((prompt or "").strip().lower().split())
    if not text:
        return ("run", "unknown")
    words = re.split(r"[^a-z0-9]+", text)
    words = [w for w in words if w]
    verb = words[0] if words else "run"
    object_words = words[1:6]
    return (verb, " ".join(object_words) or "unknown")


def normalize_trigger(
    prompt: str, tool_calls: Optional[List[Dict[str, Any]]] = None
) -> str:
    """Normalized task signature: verb + object + sorted tool set."""
    verb, obj = _verb_object(prompt)
    tools = sorted(
        {
            str(c.get("tool") or c.get("name") or "").strip().lower()
            for c in (tool_calls or [])
            if (c.get("tool") or c.get("name"))
        }
    )
    return f"{verb}:{obj}:[{','.join(tools)}]"


def trigger_hash(trigger: str) -> str:
    return _hash(trigger.strip().lower())


def _infer_kind(task_type: str, tool_calls: Optional[List[Dict[str, Any]]]) -> str:
    tt = (task_type or "").strip().lower()
    if tt in KB_KINDS:
        return tt
    if tt in {"prompt", "prompt_only", "text", "answer", "draft"}:
        return "prompt_snippet"
    if tt in {"env", "environment", "infra", "setup", "config", "probe"}:
        return "env_fact"
    if tool_calls:
        return "tool_recipe"
    return "procedure"


def _steps_from(tool_calls: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    steps: List[Dict[str, Any]] = []
    for i, call in enumerate(tool_calls or []):
        name = call.get("tool") or call.get("name") or "unknown"
        args = call.get("params") or call.get("args") or call.get("arguments") or {}
        steps.append({"order": i + 1, "tool": str(name), "args": _redact(args)})
    return steps


def _merge_steps(
    existing: Optional[List[Dict[str, Any]]], incoming: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Merge steps by (tool, redacted args), keeping the earliest order."""
    merged: List[Dict[str, Any]] = list(existing or [])
    seen = {
        (s.get("tool"), json.dumps(s.get("args"), sort_keys=True, default=str))
        for s in merged
    }
    for step in incoming:
        sig = (step.get("tool"), json.dumps(step.get("args"), sort_keys=True, default=str))
        if sig in seen:
            continue
        seen.add(sig)
        merged.append(step)
    merged.sort(key=lambda s: s.get("order", 0))
    for i, step in enumerate(merged):
        step["order"] = i + 1
    return merged


def _recency_weight(last_seen_ms: int, now_ms: Optional[int] = None) -> float:
    """Half-life decay: weight 1.0 when fresh, halving every 7 days."""
    now = now_ms if now_ms is not None else _now_ms()
    age_days = max(0.0, (now - int(last_seen_ms or 0)) / 86_400_000.0)
    return 0.5 ** (age_days / 7.0)


def _eviction_score(entry: Dict[str, Any], now_ms: Optional[int] = None) -> float:
    return float(entry.get("hit_count", 1)) * _recency_weight(
        int(entry.get("last_seen_at") or entry.get("created_at") or 0), now_ms
    )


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
                if not line