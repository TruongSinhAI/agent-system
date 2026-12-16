"""Post-task knowledge distillation.

Runs after every completed task (success or failure) and upserts one
structured entry into the knowledge base.

Schema::

    {
        "task_id": str,
        "intent": str,
        "tool_chain": [str, ...],
        "params_hash": str,
        "duration_ms": int,
        "tokens": int,
        "outcome": "success" | "failure",
        "lesson": str,
        "tags": [str, ...],
    }

The dedupe key is the task's tool chain combined with the intent embedding, so
repeated task types collapse into a single entry carrying an incrementing
``seen_count`` and a rolling ``avg_duration_ms``.

Distillation is dispatched to a non-blocking background thread with a 5s
timeout, so it never adds to task latency.
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

DISTILL_TIMEOUT_S = 5.0
EMBEDDING_BUCKETS = 64


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

@dataclass
class DistilledEntry:
    task_id: str
    intent: str
    tool_chain: List[str]
    params_hash: str
    duration_ms: int
    tokens: int
    outcome: str  # "success" | "failure"
    lesson: str
    tags: List[str] = field(default_factory=list)
    # bookkeeping for collapsed repeats
    seen_count: int = 1
    avg_duration_ms: float = 0.0
    embedding: List[float] = field(default_factory=list)
    key: str = ""
    last_seen: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("embedding", None)
        d.pop("key", None)
        return d


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _params_hash(params: Any) -> str:
    try:
        blob = json.dumps(params, sort_keys=True, default=str)
    except (TypeError, ValueError):
        blob = repr(params)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _embed_intent(intent: str) -> List[float]:
    """Cheap deterministic intent embedding (hashed bag-of-words)."""
    vec = [0.0] * EMBEDDING_BUCKETS
    for tok in intent.lower().split():
        vec[int(hashlib.md5(tok.encode()).hexdigest(), 16) % EMBEDDING_BUCKETS] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def _dedupe_key(tool_chain: Iterable[str], embedding: List[float]) -> str:
    chain = "|".join(tool_chain)
    sig = ",".join(f"{v:.4f}" for v in embedding)
    return hashlib.sha1(f"{chain}::{sig}".encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Knowledge base
# --------------------------------------------------------------------------

class KnowledgeBase:
    """Thread-safe store keyed by the tool-chain + intent-embedding dedupe key."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, DistilledEntry] = {}

    def upsert(self, entry: DistilledEntry) -> DistilledEntry:
        with self._lock:
            existing = self._entries.get(entry.key)
            if existing is None:
                entry.avg_duration_ms = float(entry.duration_ms)
                self._entries[entry.key] = entry
                return entry
            existing.seen_count += 1
            n = existing.seen_count
            # rolling mean
            existing.avg_duration_ms += (entry.duration_ms - existing.avg_duration_ms) / n
            existing.last_seen = entry.last_seen
            if entry.outcome == "failure":
                existing.outcome = "failure"
                existing.lesson = entry.lesson or existing.lesson
            for tag in entry.tags:
                if tag not in existing.tags:
                    existing.tags.append(tag)
            return existing

    def all(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [e.to_dict() for e in self._entries.values()]

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


# --------------------------------------------------------------------------
# Distiller
# --------------------------------------------------------------------------

class PostTaskDistiller:
    """Non-blocking post-task distiller.

    ``submit`` never blocks: it enqueues the entry and returns immediately.
    A background worker applies the upsert, bounded by a 5s timeout so a slow
    knowledge base can never stall task completion.
    """

    def __init__(
        self,
        kb: Optional[KnowledgeBase] = None,
        timeout_s: float = DISTILL_TIMEOUT_S,
        max_queue: int = 1024,
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> None:
        self.kb = kb or KnowledgeBase()
        self.timeout_s = timeout_s
        self._q: "queue.Queue[Optional[DistilledEntry]]" = queue.Queue(maxsize=max_queue)
        self._on_error = on_error
        self._stop = threading.Event()
        self._worker = threading.Thread(
            target=self._run, name="post-task-distiller", daemon=True
        )
        self._worker.start()

    # -- public API ------------------------------------------------------

    def submit(
        self,
        task_id: str,
        intent: str,
        tool_chain: Iterable[str],
        params: Any = None,
        duration_ms: int = 0,
        tokens: int = 0,
        outcome: str = "success",
        lesson: str = "",
        tags: Optional[List[str]] = None,
    ) -> None:
        """Fire-and-forget. Returns immediately; never raises."""
        chain = list(tool_chain)
        embedding = _embed_intent(intent)
        entry = DistilledEntry(
            task_id=task_id or uuid.uuid4().hex,
            intent=intent,
            tool_chain=chain,
            params_hash=_params_hash(params),
            duration_ms=int(duration_ms),
            tokens=int(tokens),
            outcome=outcome,
            lesson=lesson,
            tags=list(tags or []),
            embedding=embedding,
            key=_dedupe_key(chain, embedding),
            last_seen=time.time(),
        )
        try:
            self._q.put_nowait(entry)
        except queue.Full:
            pass  # drop rather than block the task

    def distill(self, task_result: Dict[str, Any]) -> None:
        """Convenience wrapper over a completed task result dict."""
        self.submit(
            task_id=task_result.get("task_id", ""),
            intent=task_result.get("intent", ""),
            tool_chain=task_result.get("tool_chain", []),
            params=task_result.get("params"),
            duration_ms=task_result.get("duration_ms", 0),
            tokens=task_result.get("tokens", 0),
            outcome=task_result.get("outcome", "success"),
            lesson=task_result.get("lesson", ""),
            tags=task_result.get("tags"),
        )

    def drain(self, timeout: Optional[float] = None) -> bool:
        """Block until the queue is empty (used by tests / shutdown)."""
        deadline = time.time() + (timeout if timeout is not None else self.timeout_s)
        while not self._q.empty():
            if time.time() > deadline:
                return False
            time.sleep(0.005)
        return True

    def close(self) -> None:
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        self._worker.join(timeout=self.timeout_s)

    # -- internals -------------------------------------------------------

    def _run(self) -> None:
        while