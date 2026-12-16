"""Post-task knowledge-base hook.

Registers a hook that fires after every completed task and:

  (a) upserts the task's signature into the knowledge base, incrementing
      ``sample_count`` and recomputing ``avg_latency`` / ``avg_tokens`` as
      running means; and
  (b) when the task's grace score is below ``GRACE_CAUTION_THRESHOLD``,
      writes a ``caution`` note onto the matching entry describing what was
      slow, retried, or overridden.

The knowledge base is bounded at ``KB_MAX_ENTRIES`` entries; overflow is
evicted least-recently-successful, keyed on ``last_success_ts``.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

KB_MAX_ENTRIES = 500
GRACE_CAUTION_THRESHOLD = 0.6
NOTE_MAX_CHARS = 512


@dataclass
class KBEntry:
    signature: str
    sample_count: int = 0
    avg_latency: float = 0.0
    avg_tokens: int = 0
    last_success_ts: float = field(default_factory=time.time)
    notes: List[Dict[str, Any]] = field(default_factory=list)

    def add_note(self, kind: str, text: str) -> None:
        self.notes.append(
            {
                "kind": kind,
                "text": text[:NOTE_MAX_CHARS],
                "ts": time.time(),
            }
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signature": self.signature,
            "sample_count": self.sample_count,
            "avg_latency": self.avg_latency,
            "avg_tokens": self.avg_tokens,
            "last_success_ts": self.last_success_ts,
            "notes": list(self.notes),
        }


class KnowledgeBase:
    """Bounded, thread-safe store of task signatures."""

    def __init__(self, max_entries: int = KB_MAX_ENTRIES) -> None:
        self.max_entries = max_entries
        self._entries: "OrderedDict[str, KBEntry]" = OrderedDict()
        self._lock = threading.RLock()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, signature: str) -> Optional[KBEntry]:
        with self._lock:
            return self._entries.get(signature)

    def upsert(self, signature: str, latency: float, tokens: int,
               ts: Optional[float] = None) -> KBEntry:
        """Insert or update a signature, keeping running means."""
        ts = time.time() if ts is None else ts
        with self._lock:
            entry = self._entries.get(signature)
            if entry is None:
                entry = KBEntry(signature=signature)
            entry.sample_count += 1
            n = entry.sample_count
            entry.avg_latency += (latency - entry.avg_latency) / n
            entry.avg_tokens += (tokens - entry.avg_tokens) / n
            entry.last_success_ts = ts
            self._entries.move_to_end(signature)
            self._evict()
            return entry

    def touch(self, signature: str, ts: Optional[float] = None) -> None:
        with self._lock:
            entry = self._entries.get(signature)
            if entry is not None:
                entry.last_success_ts = time.time() if ts is None else ts
                self._entries.move_to_end(signature)

    def _evict(self) -> None:
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [e.to_dict() for e in self._entries.values()]


def task_signature(task: Dict[str, Any]) -> str:
    """Stable identity for a task: tool/kind plus a normalised arg shape."""
    kind = task.get("kind") or task.get("tool") or "task"
    args = task.get("args") or {}
    shape = ",".join(sorted(str(k) for k in args)) if isinstance(args, dict) else ""
    return f"{kind}::{shape}"


def _describe_degradations(task: Dict[str, Any]) -> str:
    parts: List[str] = []
    latency = task.get("latency")
    if latency is not None:
        parts.append(f"slow: latency={latency:.3f}s" if isinstance(latency, (int, float))
                     else f"slow: latency={latency}")
    retries = task.get("retries") or task.get("retry_count") or 0
    if retries:
        parts.append(f"retried {retries}x")
    overrides = task.get("overrides") or []
    if overrides:
        names = ", ".join(str(o) for o in overrides) if isinstance(overrides, (list, tuple)) \
            else str(overrides)
        parts.append(f"overridden: {names}")
    return "; ".join(parts) if parts else "grace score below threshold"


def make_post_task_hook(kb: KnowledgeBase) -> Callable[[Dict[str, Any]], Optional[KBEntry]]:
    def hook(task: Dict[str, Any]) -> Optional[KBEntry]:
        if not task.get("completed", True):
            return None
        sig = task_signature(task)
        latency = float(task.get("latency") or 0.0)
        tokens = int(task.get("tokens") or 0)
        entry = kb.upsert(sig, latency, tokens)

        grace = task.get("grace_score")
        if grace is not None and float(grace) < GRACE_CAUTION_THRESHOLD:
            entry.add_note("caution", f"grace={float(grace):.2f} < "
                                      f"{GRACE_CAUTION_THRESHOLD}: "
                                      f"{_describe_degradations(task)}")
        return entry

    return hook


KB = KnowledgeBase(KB_MAX_ENTRIES)
POST_TASK_HOOK = make_post_task_hook(KB)


def register_post_task_hook(registry: Any) -> None:
    """Attach the hook to a task registry / dispatcher."""
    register = getattr(registry, "register", None)
    if callable(register):
        register("post_task", POST_TASK_HOOK)
    else:
        hooks = getattr(registry, "hooks", None)
        if isinstance(hooks, dict):
            hooks.setdefault("post_task", []).append(POST_TASK_HOOK)


def run_post_task_hook(task: Dict[str, Any]) -> Optional[KBEntry]:
    return POST_TASK_HOOK(task)