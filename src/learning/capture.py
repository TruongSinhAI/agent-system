```python
"""
post_task_learning.py

Automatic post-task learning hook.

Fires after EVERY successful task (invoked from the task executor's
``finally`` block, so it covers 100% of runs -- not only failures) and
appends a structured knowledge entry to the KB.

Entry schema:
    {
        "task_id":           str,
        "task_type":         str,
        "intent_signature":  str,   # dedup key
        "tool_sequence":     list[str],
        "params_hash":       str,
        "duration_ms":       int,
        "tokens_used":       int,
        "retry_count":       int,
        "output_checksum":   str,
        "embedding":         list[float],
    }

Deduplication
-------------
Entries are keyed by ``intent_signature``. 1269 daily tasks that share an
intent collapse into a small set of canonical patterns: the first occurrence
creates the row, subsequent occurrences merge into it (observed count,
duration/token/retry statistics, and the most recent tool sequence are
updated) instead of appending 1269 near-identical rows.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, Iterable, List, Optional

KB_VERSION = 1

# --------------------------------------------------------------------------
# Entry
# --------------------------------------------------------------------------


@dataclass
class KnowledgeEntry:
    task_id: str
    task_type: str
    intent_signature: str
    tool_sequence: List[str] = field(default_factory=list)
    params_hash: str = ""
    duration_ms: int = 0
    tokens_used: int = 0
    retry_count: int = 0
    output_checksum: str = ""
    embedding: List[float] = field(default_factory=list)

    # bookkeeping added by the dedup/merge path (not part of the wire schema)
    observed_count: int = 1
    first_seen_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    last_seen_ms: int = field(default_factory=lambda: int(time.time() * 1000))

    SCHEMA_FIELDS = (
        "task_id",
        "task_type",
        "intent_signature",
        "tool_sequence",
        "params_hash",
        "duration_ms",
        "tokens_used",
        "retry_count",
        "output_checksum",
        "embedding",
    )

    def to_dict(self) -> Dict[str, Any]:
        return {k: getattr(self, k) for k in self.SCHEMA_FIELDS}


# --------------------------------------------------------------------------
# Signature helpers
# --------------------------------------------------------------------------


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def params_hash(params: Dict[str, Any]) -> str:
    """Stable hash of the task parameters (order-insensitive)."""
    return hashlib.sha256(_canonical(params or {}).encode("utf-8")).hexdigest()[:16]


def output_checksum(output: Any) -> str:
    return hashlib.sha256(_canonical(output).encode("utf-8")).hexdigest()[:32]


def intent_signature(
    task_type: str,
    tool_sequence: Iterable[str],
    params: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Dedup key.  Deliberately ignores volatile fields (timestamps, ids,
    free-text) so that 1269 near-identical daily runs collapse into one
    canonical pattern.
    """
    sig = {
        "task_type": task_type,
        "tools": [t for t in (tool_sequence or []) if t],
        "param_keys": sorted((params or {}).keys()),
    }
    return hashlib.sha256(_canonical(sig).encode("utf-8")).hexdigest()[:24]


def embed(text: str, dim: int = 64) -> List[float]:
    """Deterministic stand-in embedding; swap for a real encoder in prod."""
    digest = hashlib.sha512(text.encode("utf-8")).digest()
    vec = [ (b - 128) / 128.0 for b in digest[:dim] ]
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [round(v / norm, 6) for v in vec]


# --------------------------------------------------------------------------
# KB
# --------------------------------------------------------------------------


class KnowledgeBase:
    """In-memory KB with intent_signature dedup. 0 entries at start."""

    def __init__(self) -> None:
        self._entries: Dict[str, KnowledgeEntry] = {}
        self._lock = threading.RLock()

    def __len__(self) -> int:
        return len(self._entries)

    @property
    def entries(self) -> List[KnowledgeEntry]:
        with self._lock:
            return list(self._entries.values())

    def upsert(self, entry: KnowledgeEntry) -> tuple[KnowledgeEntry, bool]:
        """Insert, or merge into the existing row for this intent_signature."""
        with self._lock:
            existing = self._entries.get(entry.intent_signature)
            if existing is None:
                self._entries[entry.intent_signature] = entry
                return entry, True

            existing.observed_count += 1
            existing.last_seen_ms = entry.last_seen_ms
            existing.tool_sequence = entry.tool_sequence
            existing.output_checksum = entry.output_checksum
            existing.task_id = entry.task_id
            existing.tokens_used = entry.tokens_used
            existing.retry_count = entry.retry_count
            existing.duration_ms = entry.duration_ms
            return existing, False

    def get(self, intent_signature: str) -> Optional[KnowledgeEntry]:
        with self._lock:
            return self._entries.get(intent_signature)


KB = KnowledgeBase()  # currently 0 entries


# --------------------------------------------------------------------------
# Hook
# --------------------------------------------------------------------------


def record_task(
    *,
    task_id: str,
    task_type: str,
    tool_sequence: Iterable[str],
    params: Optional[Dict[str, Any]] = None,
    duration_ms: int = 0,
    tokens_used: int = 0,
    retry_count: int = 0,
    output: Any = None,
    kb: KnowledgeBase = KB,
) -> KnowledgeEntry:
    """Build a schema-conformant entry and dedup-merge it into the KB."""
    tools = [str(t) for t in (tool_sequence or [])]
    sig = intent_signature(task_type, tools, params)
    entry = KnowledgeEntry(
        task_id=task_id,
        task_type=task_type,
        intent_signature=sig,
        tool_sequence=tools,
        params_hash=params_hash(params),
        duration_ms=int(duration_ms),
        tokens_used=int(tokens_used),
        retry_count=int(retry_count),
        output_checksum=output_checksum(output),
        embedding=embed(f"{task_type}:{'->'.join(tools)}"),
    )
    kb.upsert(entry)
    return entry


def post_task_hook(executor: "TaskExecutor") -> None:
    """
    Called from the executor's finally-block.  Never raises: a learning
    failure must not mask the task result.
    """
    try:
        record_task(
            task_id=executor.task_id,
            task_type=executor.task_type,
            tool_sequence=executor.tool_sequence,
            params=executor.params,
            duration_ms=int((time.perf_counter() - executor._t0) * 1000),
            tokens_used=executor.tokens_used,
            retry_count=executor.retry_count,
            output=executor.result,
        )
    except Exception:  # pragma: no cover - hook must be non-fatal
        pass


# --------------------------------------------------------------------------
# Executor integration
# --------------------------------------------------------------------------


class TaskExecutor:
    def __init__(self, runner: Callable[..., Any]) -> None:
        self._runner = runner
        self.task_id: str = ""
        self.task_type: str = ""
        self.tool_sequence: List[str] = []
        self.params: Dict[str, Any] = {}
        self.result: Any = None
        self.tokens_used: int = 0
        self.retry_count: int = 0
        self._t0: float = time.perf_counter()

    def run(self, task_id: str, task_type: str, params: Dict[str, Any]) -> Any:
        self.task_id = task_id
        self.task_type = task_type
        self.params = params or {}
        self._t0 = time.perf_counter()
        try:
            self.result = self._runner