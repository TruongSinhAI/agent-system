```python
"""Automatic post-task knowledge capture.

Exposes ``@capture_knowledge``, a decorator that wraps any agent task and
records what happened without the agent having to remember to do it.

On success the wrapper extracts

    (task_signature, tool_call_sequence, prompt_used, duration, tokens)

and upserts a knowledge entry keyed by the *normalized* task signature whose
value is the winning tool sequence plus the prompt that produced it.  An
existing entry with the same key has its ``hits`` counter incremented.

On failure the very same record shape is written with ``outcome='failure'``
and the error string, so retrieval can rank known-bad approaches last.

Entries that have not been hit in ``DECAY_AFTER_DAYS`` (30) are decayed.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import os
import re
import threading
import time
import traceback
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DECAY_AFTER_DAYS: float = 30.0
DECAY_FACTOR: float = 0.5
KNOWLEDGE_PATH = Path(os.environ.get("KNOWLEDGE_PATH", ".knowledge.json"))

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_STOPWORDS = {"the", "a", "an", "to", "for", "of", "and", "or", "on", "in", "is"}


# --------------------------------------------------------------------------
# signature normalization
# --------------------------------------------------------------------------


def normalize_task_signature(signature: str) -> str:
    """Reduce a task signature to a stable, collision-resistant key.

    Lowercases, strips punctuation, drops stop words, collapses whitespace and
    appends a short hash of the original so that near-identical phrasings that
    differ only in a meaningful token still get distinct keys.
    """
    text = _NON_ALNUM.sub(" ", str(signature).lower()).strip()
    words = [w for w in text.split() if w not in _STOPWORDS]
    stem = " ".join(words) or "untitled"
    digest = hashlib.sha1(str(signature).encode("utf-8")).hexdigest()[:8]
    return f"{stem}#{digest}"


# --------------------------------------------------------------------------
# record shape
# --------------------------------------------------------------------------


@dataclass
class KnowledgeRecord:
    key: str
    task_signature: str
    tool_call_sequence: List[str] = field(default_factory=list)
    prompt_used: str = ""
    duration: float = 0.0
    tokens: int = 0
    outcome: str = "success"
    error: str = ""
    hits: int = 1
    created_at: float = field(default_factory=time.time)
    last_hit_at: float = field(default_factory=time.time)
    weight: float = 1.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "KnowledgeRecord":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


# --------------------------------------------------------------------------
# extraction helpers (best effort, never raise)
# --------------------------------------------------------------------------


def _extract_tools(args: Sequence[Any], kwargs: Dict[str, Any]) -> List[str]:
    """Pull a tool-call sequence out of the call arguments, if present."""
    for source in (kwargs.get("tool_call_sequence"), kwargs.get("tools")):
        if source is None:
            continue
        if isinstance(source, str):
            return [source]
        if isinstance(source, Iterable):
            return [str(t) for t in source]
    for value in list(args) + list(kwargs.values()):
        if isinstance(value, (list, tuple)) and value and all(
            isinstance(v, str) for v in value
        ):
            return [str(v) for v in value]
    return []


def _extract_prompt(args: Sequence[Any], kwargs: Dict[str, Any]) -> str:
    for key in ("prompt", "prompt_used", "instruction"):
        if key in kwargs:
            return str(kwargs[key])
    for value in args:
        if isinstance(value, str):
            return value
    return ""


def _extract_signature(name: str, args: Sequence[Any], kwargs: Dict[str, Any]) -> str:
    for key in ("task_signature", "signature", "task"):
        if key in kwargs:
            return str(kwargs[key])
    if args and isinstance(args[0], str):
        return args[0]
    return name


def _extract_metrics(kwargs: Dict[str, Any]) -> tuple[float, int]:
    duration = kwargs.get("duration")
    tokens = kwargs.get("tokens")
    return (
        float(duration) if isinstance(duration, (int, float)) else 0.0,
        int(tokens) if isinstance(tokens, (int, float)) else 0,
    )


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------


class KnowledgeStore:
    """JSON-backed store with upsert, hit counting and 30-day decay."""

    def __init__(self, path: Path = KNOWLEDGE_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    # -- persistence -------------------------------------------------------

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text() or "{}")
        except (json.JSONDecodeError, OSError):
            return {}

    def _save(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
        tmp.replace(self.path)

    # -- operations --------------------------------------------------------

    def decay_stale(self, now: Optional[float] = None) -> int:
        """Halve the weight of every entry untouched for DECAY_AFTER_DAYS."""
        now = now if now is not None else time.time()
        cutoff = now - DECAY_AFTER_DAYS * 86400.0
        decayed = 0
        with self._lock:
            data = self._load()
            for entry in data.values():
                if entry.get("last_hit_at", now) < cutoff and entry.get(
                    "weight", 1.0
                ) > 0.01:
                    entry["weight"] = round(entry.get("weight", 1.0) * DECAY_FACTOR, 6)
                    decayed += 1
            if decayed:
                self._save(data)
        return decayed

    def upsert(self, record: KnowledgeRecord) -> KnowledgeRecord:
        with self._lock:
            data = self._load()
            existing = data.get(record.key)
            if existing:
                existing["hits"] = int(existing.get("hits", 0)) + 1
                existing["last_hit_at"] = time.time()
                existing["weight"] = min(1.0, existing.get("weight", 1.0) + 0.1)
                if record.outcome == "success":
                    existing["tool_call_sequence"] = record.tool_call_sequence
                    existing["prompt_used"] = record.prompt_used
                    existing["duration"] = record.duration
                    existing["tokens"] = record.tokens
                    existing["outcome"] = "success"
                    existing["error"] = ""
                data[record.key] = existing
                self._save(data)
                return KnowledgeRecord.from_dict(existing)
            data[record.key] = record.to_dict()
            self._save(data)
            return record

    def get(self, key: str) -> Optional[KnowledgeRecord]:
        with self._lock:
            entry = self._load().get(normalize_task_signature(key))
            return KnowledgeRecord.from_dict(entry) if entry else None

    def rank(self, signature: str) -> List[KnowledgeRecord]:
        """Known-bad (failure) entries sort last; then by weight and hits."""
        with self._lock:
            entries = [
                KnowledgeRecord.from_dict(e)
                for e in self._load().values()
                if normalize_task_signature(e["task_signature"])
                == normalize_task_signature(signature)
            ]
        return sorted(
            entries,
            key=lambda r: (
                r.outcome == "failure",
                -r.weight * max(r.hits, 1),
                -r.last_hit_at,
            ),
        )


STORE = KnowledgeStore()


def capture_knowledge(fn: Optional[Callable] =