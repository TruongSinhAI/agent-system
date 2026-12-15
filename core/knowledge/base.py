```python
"""
auto_ingest.py — post-task knowledge capture hook.

Runs after every task completion. Serializes the task's prompt, tool-call
sequence, arguments, and final output into a KnowledgeEntry, deduplicating on
a hash of (task_type + normalized tool_sequence) so that repeated identical
workflows collapse into a single entry with an incrementing `seen_count` and a
rolling average of duration/tokens.

The store is capped at 5000 entries with LRU eviction keyed on `seen_count`
(the least-frequently-seen entries are evicted first).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence


MAX_ENTRIES = 5000


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

@dataclass
class KnowledgeEntry:
    task_type: str
    tool_sequence: List[str]
    args_schema: Dict[str, Any]
    duration_ms: float
    token_count: int
    success: bool

    # dedup / aggregation bookkeeping
    dedup_hash: str = ""
    seen_count: int = 1
    prompt: str = ""
    final_output: str = ""
    created_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def normalize_tool_sequence(tools: Iterable[str]) -> List[str]:
    """Lowercase, strip, and drop empty tool names."""
    return [str(t).strip().lower() for t in tools if str(t).strip()]


def args_schema_of(args: Any) -> Dict[str, Any]:
    """Structural schema of the argument payload (keys + types, no values)."""
    if isinstance(args, dict):
        return {k: type(v).__name__ for k, v in sorted(args.items())}
    if isinstance(args, (list, tuple)):
        return {"_len": len(args), "_types": [type(a).__name__ for a in args]}
    return {"_type": type(args).__name__}


def dedup_hash_of(task_type: str, tool_sequence: Sequence[str]) -> str:
    payload = task_type.strip().lower() + "|" + "->".join(tool_sequence)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class KnowledgeStore:
    """Bounded, dedup-aware store of KnowledgeEntry objects."""

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self.max_entries = max_entries
        self._entries: "OrderedDict[str, KnowledgeEntry]" = OrderedDict()
        self._lock = threading.RLock()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, dedup_hash: str) -> Optional[KnowledgeEntry]:
        with self._lock:
            return self._entries.get(dedup_hash)

    def upsert(self, entry: KnowledgeEntry) -> KnowledgeEntry:
        """Insert or merge on dedup_hash; evict LRU-by-seen_count if full."""
        with self._lock:
            existing = self._entries.get(entry.dedup_hash)
            if existing is not None:
                self._merge(existing, entry)
                self._entries.move_to_end(entry.dedup_hash)
                return existing
            self._entries[entry.dedup_hash] = entry
            self._evict_if_full()
            return entry

    @staticmethod
    def _merge(existing: KnowledgeEntry, incoming: KnowledgeEntry) -> None:
        n = existing.seen_count
        total = n + 1
        existing.duration_ms = (
            existing.duration_ms * n + incoming.duration_ms
        ) / total
        existing.token_count = int(
            round((existing.token_count * n + incoming.token_count) / total)
        )
        existing.seen_count = total
        existing.last_seen_at = incoming.last_seen_at
        if incoming.success:
            existing.success = True

    def _evict_if_full(self) -> None:
        while len(self._entries) > self.max_entries:
            victim = min(
                self._entries.items(), key=lambda kv: kv[1].seen_count
            )[0]
            del self._entries[victim]

    def all_entries(self) -> List[KnowledgeEntry]:
        with self._lock:
            return list(self._entries.values())


# ---------------------------------------------------------------------------
# Hook
# ---------------------------------------------------------------------------

class AutoIngestHook:
    """Attach to a task runner; call `on_task_complete` after each task."""

    def __init__(self, store: Optional[KnowledgeStore] = None) -> None:
        self.store = store or KnowledgeStore()

    def on_task_complete(
        self,
        *,
        task_type: str,
        prompt: str,
        tool_calls: Sequence[Dict[str, Any]],
        final_output: str,
        duration_ms: float,
        token_count: int,
        success: bool,
    ) -> KnowledgeEntry:
        tool_sequence = normalize_tool_sequence(
            tc.get("tool", tc.get("name", "")) for tc in tool_calls
        )
        args_schema: Dict[str, Any] = {}
        for tc in tool_calls:
            name = str(tc.get("tool", tc.get("name", ""))).strip().lower()
            args_schema[name] = args_schema_of(tc.get("arguments"))

        entry = KnowledgeEntry(
            task_type=task_type.strip().lower(),
            tool_sequence=tool_sequence,
            args_schema=args_schema,
            duration_ms=float(duration_ms),
            token_count=int(token_count),
            success=bool(success),
            dedup_hash=dedup_hash_of(task_type, tool_sequence),
            prompt=prompt,
            final_output=final_output,
        )
        return self.store.upsert(entry)

    # convenience: use as a decorator around a task function
    def wrap(self, fn, *, task_type: str):
        def inner(*args, **kwargs):
            t0 = time.perf_counter()
            result = fn(*args, **kwargs)
            self.on_task_complete(
                task_type=task_type,
                prompt=str(kwargs.get("prompt", "")),
                tool_calls=list(kwargs.get("tool_calls", []) or []),
                final_output=str(result),
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                token_count=int(kwargs.get("token_count", 0)),
                success=bool(kwargs.get("success", True)),
            )
            return result
        return inner


HOOK = AutoIngestHook()
on_task_complete = HOOK.on_task_complete
```