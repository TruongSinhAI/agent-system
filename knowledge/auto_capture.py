"""Automatic knowledge capture for completed tasks.

Every task that finishes writes exactly one JSONL record to
``knowledge/base.jsonl``::

    {
      "task_id": "...",
      "timestamp": "2024-01-01T00:00:00.000000+00:00",
      "intent": "...",
      "tools_used": ["..."],
      "steps": 0,
      "duration_ms": 0,
      "tokens": 0,
      "outcome": "success" | "failure",
      "success_signature": "tool_a->tool_b:4:ok"
    }

Records are classified as ``outcome_pattern`` (what worked) on success and
``anti_pattern`` (what did not) on failure.  Records are deduplicated by a
hash of ``intent + tools_used`` so that repeated, similar tasks collapse into
a single entry carrying ``seen_count`` and ``avg_duration_ms``.

The hook is wired into the task runner's ``finally`` block and is designed to
never block or fail the task: all work happens on a daemon writer thread, the
queue is bounded and drops on overflow, and every exception is swallowed.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
KNOWLEDGE_FILE = KNOWLEDGE_DIR / "base.jsonl"

RECORD_FIELDS = (
    "task_id",
    "timestamp",
    "intent",
    "tools_used",
    "steps",
    "duration_ms",
    "tokens",
    "outcome",
    "success_signature",
)

OUTCOME_PATTERN = "outcome_pattern"
ANTI_PATTERN = "anti_pattern"

MAX_QUEUE = 1024

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_intent(intent: str) -> str:
    return " ".join(str(intent or "").lower().split())


def _normalize_tools(tools: Iterable[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for t in tools or ():
        name = str(t or "").strip().lower()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def _dedupe_key(intent: str, tools: Sequence[str]) -> str:
    payload = _normalize_intent(intent) + "|" + "->".join(tools)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _success_signature(tools: Sequence[str], steps: int, outcome: str) -> str:
    chain = "->".join(tools) if tools else "-"
    return f"{chain}:{max(int(steps or 0), 0)}:{'ok' if outcome == 'success' else 'fail'}"


# --------------------------------------------------------------------------
# Hook
# --------------------------------------------------------------------------


@dataclass
class TaskResult:
    """The minimal shape the runner hands to :meth:`KnowledgeCaptureHook.capture