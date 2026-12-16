```python
"""
Post-task knowledge extraction and ingestion.

Runs on EVERY completed task (successes included, not only failures).

Pipeline
--------
1. Extract from the task record:
     - task intent            (raw natural-language request)
     - tool / action sequence (ordered action trace)
     - final artifacts        (files, messages, side effects)
     - outcome metrics        (tokens, wall-clock time, self-corrections)
2. Normalize the intent into a canonical query string.
3. Embed the canonical query and upsert into the knowledge base with the schema:
       {
         id, canonical_intent, embedding, action_trace,
         outcome_metrics, created_at, hit_count, last_hit_at
       }
4. Deduplicate by cosine similarity > 0.92 against existing entries;
   a near-duplicate increments ``hit_count`` / ``last_hit_at`` instead of
   creating a new row.

Automatic post-task hook
------------------------
``PostTaskIngestHook`` is wired into the task executor's completion callback so
that every successful task immediately produces a structured knowledge entry
capturing:

    - task_type / intent
    - the exact tool / agent chain used (ordered, with per-step status)
    - the input signature (normalized, order-stable parameter digest)
    - duration and token cost
    - a one-line "why it worked" summary

Entries are deduplicated by ``dedupe_key = sha1(task_type + tool_chain)``; a
repeat of the same key increments ``seen_count`` (and refreshes
``last_seen_at`` / rolling cost averages) instead of creating a new row. At
96 tasks/day this yields ~96 entries/day, collapsing to far fewer distinct rows.

Public API
----------
    ingest_success(task_record) -> kb_entry_id
    KBIngestWorker              -> background worker, batched every 60s
    PostTaskIngestHook          -> synchronous completion callback
    wire_completion_callback(executor, hook) -> executor

Example
-------
    kb = KnowledgeBase(conn)
    ingest_success(task_record, kb=kb)

    hook = PostTaskIngestHook(kb)
    wire_completion_callback(executor, hook)

    worker = KBIngestWorker(kb, batch_interval=60.0)
    worker.start()
    ...
    worker.submit(task_record)
    worker.stop()
"""

from __future__ import annotations

import hashlib
import json
import math
import queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_EMBEDDING_DIM = 384
DEFAULT_SIMILARITY_THRESHOLD = 0.92
DEFAULT_BATCH_INTERVAL_SECONDS = 60.0
DEFAULT_BATCH_MAX_SIZE = 64
DEFAULT_QUEUE_MAXSIZE = 10_000

KB_TABLE = "kb_entries"

# Dedup key for the automatic post-task hook: sha1(task_type + tool_chain).
DEDUPE_KEY_PREFIX = "ptk1"

# Rolling-window fields kept on a duplicate hit.
COST_EWMA_ALPHA = 0.25


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# 1. Extraction
# --------------------------------------------------------------------------- #


@dataclass
class ExtractedTask:
    """Everything the extractor pulls out of a completed task record."""

    task_id: str
    raw_intent: str
    action_trace: List[Dict[str, Any]] = field(default_factory=list)
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    duration_seconds: float = 0.0
    self_corrections: List[Dict[str, Any]] = field(default_factory=list)
    status: str = "success"
    created_at: datetime = field(default_factory=_utcnow)

    @property
    def total_tokens(self) -> int:
        return int(self.tokens_in) + int(self.tokens_out)

    def outcome_metrics(self) -> Dict[str, Any]:
        return {
            "tokens_in": int(self.tokens_in),
            "tokens_out": int(self.tokens_out),
            "tokens_total": self.total_tokens,
            "duration_seconds": round(float(self.duration_seconds), 4),
            "artifact_count": len(self.artifacts),
            "step_count": len(self.action_trace),
            "self_correction_count": len(self.self_corrections),
            "status": self.status,
        }


def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _get(record: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    """Fetch the first present key from a mapping, tolerating nested dicts."""
    for key in keys:
        if isinstance(record, Mapping) and key in record:
            return record[key]
    return default


def extract_task(task_record: Mapping[str, Any]) -> ExtractedTask:
    """Extract intent, action trace, artifacts, costs and self-corrections."""
    raw_intent = str(
        _get(
            task_record,
            "intent",
            "task_intent",
            "query",
            "prompt",
            "request",
            "description",
            default="",
        )
        or ""
    ).strip()

    raw_actions = _as_list(
        _get(task_record, "action_trace", "actions", "steps", "tool_calls", default=[])
    )
    action_trace = [_normalize_action(a) for a in raw_actions]

    artifacts = [
        _normalize_artifact(a)
        for a in _as_list(
            _get(
                task_record,
                "artifacts",
                "outputs",
                "produced_files",
                "results",
                default=[],
            )
        )
    ]

    corrections = [
        _normalize_correction(c)
        for c in _as_list(
            _get(
                task_record,
                "self_corrections",
                "corrections",
                "retries",
                "self_heals",
                default=[],
            )
        )
    ]

    usage = _get(task_record, "usage", "token_usage", "cost", default={}) or {}
    tokens_in = int(_get(usage, "input_tokens", "prompt_tokens", "tokens_in", default=0) or 0)
    tokens_out = int(_get(usage, "output_tokens", "completion_tokens", "tokens_out", default=0) or 0)
    if not tokens_in and not tokens_out:
        tokens_in = int(_get(task_record, "tokens_in", default=0) or 0)
        tokens_out = int(_get(task_record, "tokens_out", default=0) or 0)

    duration = _get(task_record, "duration_seconds", "elapsed_seconds", "time_cost", default=0.0)
    try:
        duration = float(duration or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    status = str(_get(task_record, "status", "outcome", default="success") or "success").lower()

    return ExtractedTask(
        task_id=str(_get(task_record, "id", "task_id", default=uuid.uuid4().hex)),
        raw_intent=raw_intent,
        action_trace=action_trace,
        artifacts=artifacts,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        duration_seconds=duration,
        self_corrections=corrections,
        status=status,
        created_at=_utcnow(),
    )


def _normalize_action(action: Any) -> Dict[str, Any]:
    if not isinstance(action, Mapping):
        return {"tool": str(action), "args_digest": "", "ok": True}
    return {
        "tool": str(
            _get(action, "tool", "name", "action", "function", default="unknown") or "unknown"
        ),
        "args_digest": _digest(_get(action, "args", "arguments", "params", "input")),
        "ok": bool(_get(action, "ok", "success", default=True)),
        "attempt": int(_get(action, "attempt", "retry