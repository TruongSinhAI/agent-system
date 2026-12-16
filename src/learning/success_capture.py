```python
"""Post-task reflection hook.

Runs asynchronously after every task that completes with status=success.

Extracts a reflection tuple from the task record:

    (task_type, inputs_signature, tools_used, duration_ms, output_hash)

and, when the task is notable -- i.e. it took longer than the 90th-percentile
baseline duration for its task_type, or it reused a tool chain that has already
been observed 3+ times -- writes a structured lesson record into the knowledge
base:

    {
        "pattern_id": str,
        "trigger_signature": str,
        "winning_strategy": str,
        "steps": [str, ...],
        "avg_duration_ms": float,
        "confidence": float,
        "source_task_ids": [str, ...],
    }

The hook is fire-and-forget: it is dispatched on a background thread so it never
adds latency to the task path.  Records are deduplicated by
``trigger_signature``; a repeated identical task increments the entry's counter
(``occurrences`` / ``source_task_ids``) instead of creating a new entry.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------

PCTILE_THRESHOLD = 0.90          # 90th-percentile duration baseline
TOOL_CHAIN_REUSE_THRESHOLD = 3   # tool chain seen 3+ times
MIN_SAMPLES_FOR_PCTILE = 5       # samples needed before p90 is meaningful
KNOWLEDGE_BASE_PATH = os.environ.get("KB_PATH", "knowledge_base.jsonl")
WORKER_COUNT = 1
QUEUE_MAXSIZE = 1024


# --------------------------------------------------------------------------
# Signature helpers
# --------------------------------------------------------------------------

def _stable_hash(payload: Any) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def inputs_signature(inputs: Mapping[str, Any]) -> str:
    """Order-insensitive signature of a task's inputs."""
    return _stable_hash(dict(inputs or {}))


def tools_used_signature(tools: Sequence[str]) -> str:
    """Signature of the ordered tool chain actually executed."""
    return " -> ".join(tools or [])


def trigger_signature(
    task_type: str,
    in_sig: str,
    chain_sig: str,
) -> str:
    """Deduplication key: identical tasks collapse onto one lesson record."""
    return _stable_hash({"t": task_type, "i": in_sig, "c": chain_sig})


# --------------------------------------------------------------------------
# Reflection tuple
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Reflection:
    task_id: str
    task_type: str
    inputs_signature: str
    tools_used: Tuple[str, ...]
    tool_chain: str
    duration_ms: float
    output_hash: str
    steps: Tuple[str, ...] = ()
    winning_strategy: str = ""
    completed_at: float = field(default_factory=time.time)


def extract_reflection(task: Mapping[str, Any]) -> Reflection:
    """Pull the reflection tuple out of a completed task record."""
    tools = tuple(task.get("tools_used") or ())
    return Reflection(
        task_id=str(task.get("task_id") or uuid.uuid4().hex),
        task_type=str(task.get("task_type") or "unknown"),
        inputs_signature=inputs_signature(task.get("inputs") or {}),
        tools_used=tools,
        tool_chain=tools_used_signature(tools),
        duration_ms=float(task.get("duration_ms") or 0.0),
        output_hash=str(task.get("output_hash") or ""),
        steps=tuple(task.get("steps") or ()),
        winning_strategy=str(task.get("winning_strategy") or ""),
    )


# --------------------------------------------------------------------------
# Duration baselines (per task_type, 90th percentile)
# --------------------------------------------------------------------------

class DurationBaselines:
    """Rolling per-type duration samples with a p90 accessor."""

    def __init__(self, max_samples: int = 512) -> None:
        self._samples: Dict[str, List[float]] = {}
        self._max = max_samples
        self._lock = threading.Lock()

    def record(self, task_type: str, duration_ms: float) -> None:
        with self._lock:
            bucket = self._samples.setdefault(task_type, [])
            bucket.append(float(duration_ms))
            if len(bucket) > self._max:
                del bucket[: len(bucket) - self._max]

    def p90(self, task_type: str) -> Optional[float]:
        with self._lock:
            bucket = sorted(self._samples.get(task_type, ()))
        if len(bucket) < MIN_SAMPLES_FOR_PCTILE:
            return None
        idx = min(len(bucket) - 1, int(round(PCTILE_THRESHOLD * (len(bucket) - 1))))
        return bucket[idx]


# --------------------------------------------------------------------------
# Knowledge base (append-only JSONL + in-memory index)
# --------------------------------------------------------------------------

class KnowledgeBase:
    def __init__(self, path: str = KNOWLEDGE_BASE_PATH) -> None:
        self._path = path
        self._by_signature: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._load()

    # -- persistence ------------------------------------------------------
    def _load(self) -> None:
        if not os.path.exists(self._path):
            return
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    sig = rec.get("trigger_signature")
                    if sig:
                        self._by_signature[sig] = rec
        except OSError:
            pass

    def _append(self, record: Mapping[str, Any]) -> None:
        try:
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
                fh.flush()
        except OSError:
            pass

    # -- dedup-aware write ------------------------------------------------
    def upsert(self, record: Mapping[str, Any]) -> Dict[str, Any]:
        """Insert a lesson, or bump the counter on an existing trigger_signature."""
        sig = record["trigger_signature"]
        with self._lock:
            existing = self._by_signature.get(sig)
            if existing is None:
                stored = dict(record)
                stored["occurrences"] = 1
                stored["source_task_ids"] = list(record.get("source_task_ids") or [])
                self._by_signature[sig] = stored
                self._append(stored)
                return stored

            existing["occurrences"] = int(existing.get("occurrences", 1)) + 1
            for tid in record.get("source_task_ids") or []:
                if tid not in existing["source_task_ids"]:
                    existing["source_task_ids"].append(tid)
            # Blend the observed duration into the running average.
            n = existing["occurrences"]
            prev_avg = float(existing.get("avg_duration_ms") or 0.0)
            existing["avg_duration_ms"] = prev_avg + (
                float(record["avg_duration_ms"]) - prev_avg
            ) / n
            # Confidence rises with repetition, saturating at 0.99.
            existing["confidence"] = min(
                0.99, float(existing.get("confidence") or 0.0) + 0.05
            )
            self._append(existing)
            return existing

    def get(self, trigger_signature_: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rec = self._by_signature.get(trigger_signature_)
            return dict(rec) if rec else None

    def all_records(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._by_signature.values()]


# --------------------------------------------------------------------------
# The hook
# --------------------------------------------------------------------------

class PostTaskReflectionHook:
    """Background, non-blocking post-task reflection."""

    def __init__(
        self,
        knowledge_base: Optional[KnowledgeBase] = None,
        baselines: Optional[DurationBaselines] = None,
        on_lesson: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.kb = knowledge_base or KnowledgeBase()
        self.baselines = baselines or DurationBaselines()
       