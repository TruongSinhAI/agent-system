"""Automatic post-task knowledge capture.

A single hook, ``capture_success(task_record) -> KBEntry``, runs after every
task.  It writes an entry **only** when the task clears a strict value test:

  (a) duration is below the p25 for that task type,
  (b) zero retries,
  (c) zero human corrections.

Everything else is discarded (returned as ``None``).  Surviving entries decay
(``confidence *= 0.97`` per week, pruned below ``0.3``) and gain a
``seen_count`` each time they are reused.  ``kb stats`` reports growth, reuse
rate and decay.

On top of that gate a reflection pipeline runs after every successful task:
the task is distilled into a structured JSON record (task_type, intent, tool
sequence, inputs, duration, token cost, outcome) appended to
``knowledge/entries.jsonl``, and mirrored as a human-readable digest in
``knowledge/base.md`` grouped by ``task_type``.  Records are deduped by a hash
of ``(task_type, normalized intent)`` so a repeated pattern bumps
``seen_count`` / ``last_used`` instead of duplicating.  ``KB.upsert(record)``
and ``KB.query(task_type, top_k=3)`` are the two entry points used at
prompt-build time to inject the three most similar prior successes into the
system prompt.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# policy constants
# --------------------------------------------------------------------------

WEEK_SECONDS = 7 * 24 * 60 * 60
DECAY_PER_WEEK = 0.97          # confidence *= 0.97 per week
PRUNE_BELOW = 0.3              # drop entries whose confidence falls under this
MIN_SAMPLES_FOR_P25 = 5        # need a baseline before the p25 test is meaningful
DEFAULT_STORE = os.environ.get("KB_STORE", ".kb.json")
DEFAULT_KB_DIR = os.environ.get("KB_DIR", "knowledge")
ENTRIES_JSONL = os.path.join(DEFAULT_KB_DIR, "entries.jsonl")
BASE_MD = os.path.join(DEFAULT_KB_DIR, "base.md")
DEFAULT_TOP_K = 3


def _now() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """What the runner hands to the hook after a task finishes."""

    task_type: str
    summary: str = ""
    duration_s: float = 0.0
    retries: int = 0
    corrections: int = 0
    tags: Sequence[str] = ()
    finished_at: float = field(default_factory=_now)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "TaskRecord":
        return cls(
            task_type=str(raw["task_type"]),
            summary=str(raw.get("summary", "")),
            duration_s=float(raw.get("duration_s", 0.0)),
            retries=int(raw.get("retries", 0)),
            corrections=int(raw.get("corrections", 0)),
            tags=tuple(raw.get("tags", ())),
            finished_at=float(raw.get("finished_at", _now())),
        )


@dataclass
class KBEntry:
    """A captured piece of knowledge."""

    id: str
    task_type: str
    summary: str
    duration_s: float
    p25_s: float
    confidence: float = 1.0
    seen_count: int = 0
    created_at: float = field(default_factory=_now)
    last_reused_at: Optional[float] = None
    decayed_through: float = field(default_factory=_now)
    tags: List[str] = field(default_factory=list)

    # -- decay -----------------------------------------------------------

    def decay_to(self, now: float) -> float:
        """Apply ``confidence *= 0.97`` for every whole/partial week elapsed."""
        weeks = max(0.0, (now - self.decayed_through) / WEEK_SECONDS)
        if weeks > 0.0:
            self.confidence *= DECAY_PER_WEEK ** weeks
            self.decayed_through = now
        return self.confidence

    def weeks_of_confidence_left(self) -> float:
        if self.confidence <= 0.0:
            return 0.0
        return math.log(self.confidence / PRUNE_BELOW) / math.log(DECAY_PER_WEEK)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["created_iso"] = _iso(self.created_at)
        d["last_reused_iso"] = _iso(self.last_reused_at) if self.last_reused_at else None
        d["weeks_to_prune"] = round(self.weeks_of_confidence_left(), 2)
        return d


# --------------------------------------------------------------------------
# duration baseline (p25 per task type)
# --------------------------------------------------------------------------


class DurationIndex:
    """Rolling per-task-type duration samples used for the p25 test."""

    def __init__(self, capacity: int = 512) -> None:
        self._samples: Dict[str, List[float]] = {}
        self._capacity = capacity

    def observe(self, task_type: str, duration_s: float) -> None:
        bucket = self._samples.setdefault(task_type, [])
        bucket.append(float(duration_s))
        if len(bucket) > self._capacity:
            del bucket[: len(bucket) - self._capacity]

    def count(self, task_type: str) -> int:
        return len(self._samples.get(task_type, ()))

    def p25(self, task_type: str) -> Optional[float]:
        bucket = sorted(self._samples.get(task_type, ()))
        if len(bucket) < MIN_SAMPLES_FOR_P25:
            return None
        mid = len(bucket) // 2
        lower = bucket[:mid]
        return lower[len(lower) // 2] if lower else bucket[0]

    def to_dict(self) -> Dict[str, List[float]]:
        return {k: sorted(v) for k, v in self._samples.items()}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any], capacity: int = 512) -> "DurationIndex":
        idx = cls(capacity)
        for k, v in (raw or {}).items():
            idx._samples[str(k)] = [float(x) for x in v][-capacity:]
        return idx


# --------------------------------------------------------------------------
# reflection records
# --------------------------------------------------------------------------


@dataclass
class ReflectionRecord:
    """Structured distillation of one successful task."""

    task_type: str
    intent: str
    tools: List[str] = field(default_factory=list)
    inputs: Dict[str, Any] = field(default_factory=dict)
    duration_s: float = 0.0
    token_cost: int = 0
    outcome: str = "success"
    summary: str = ""
    seen_count: int = 1
    created_at: float = field(default_factory=_now)
    last_used: float = field(default_factory=_now)
    key: str = ""

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["created_iso"] = _iso(self.created_at)
        d["last_used_iso"] = _iso(self.last_used)
        return d


def normalize_intent(intent: str) -> str:
    """Collapse whitespace, case and punctuation so near-identical intents collide."""
    text = (intent or "").lower()
    text = re.sub(r"[^a-z0-9\s]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def dedupe_key(task_type: str, intent: str) -> str:
    """Stable hash over ``(task_type, normalized intent)``."""
    payload = f"{task_type.strip().lower()}::{normalize_intent(intent)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def reflect(task_record: TaskRecord, tools: Sequence[str] = (),
            inputs: Optional[Dict[str, Any]] = None,
            token_cost: int = 