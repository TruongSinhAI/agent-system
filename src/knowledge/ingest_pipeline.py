```python
"""Auto-ingestion pipeline for the agent knowledge base.

Two entry points:

1. ``post_task_ingest(task_id, trace)`` -- a post-task hook invoked by the
   orchestrator the moment a task completes.  It loads the full execution
   trace, distils a reusable *recipe* record, deduplicates it against the
   existing knowledge base via cosine similarity over the normalized task
   signature, and either inserts a new entry or bumps ``reuse_count`` on the
   closest match.

2. ``python -m src.knowledge.ingest_pipeline --since 24h`` -- a nightly batch
   job that scans every trace produced in the given window and ingests them
   in the same way, so a missed hook never loses a run.

The knowledge store is a JSONL file at ``data/kb/entries.jsonl`` with one
entry per line::

    {
      "id": "kb_01H8...",
      "signature": "<normalized intent + tool sequence>",
      "recipe": {
        "task_signature": "...",
        "tool_call_order": ["tool.a", "tool.b"],
        "args_that_worked": {"tool.a": {"query": "..."}},
        "retries": 1,
        "latency": 12.4,
        "env_versions": {"python": "3.11.9", "sdk": "1.4.2"}
      },
      "created_at": "2025-01-01T00:00:00+00:00",
      "last_used_at": "2025-01-01T00:00:00+00:00",
      "reuse_count": 1,
      "outcome_class": "success"
    }

Design notes
------------
* Similarity is computed over hashed bag-of-grams (character 3-grams of the
  normalized signature) so the module has no third-party dependencies and the
  vectors stay sparse and cheap to compare.  ``0.85`` is the default
  threshold; above it a trace is considered a repeat of an existing recipe.
* Writes are append-only plus an atomic rewrite of the file, so a crash
  mid-ingest cannot corrupt the store.
* Everything is best-effort: ingestion failures are logged and swallowed so
  they can never break the task that triggered them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

__all__ = [
    "KnowledgeStore",
    "Recipe",
    "post_task_ingest",
    "ingest_trace",
    "normalize_signature",
    "cosine_similarity",
    "main",
]

log = logging.getLogger("knowledge.ingest_pipeline")

# --------------------------------------------------------------------------- #
# Paths & thresholds
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parents[2]

KB_PATH = Path(os.environ.get("KB_ENTRIES_PATH", REPO_ROOT / "data" / "kb" / "entries.jsonl"))
TRACE_DIR = Path(os.environ.get("TRACE_DIR", REPO_ROOT / "data" / "traces"))

SIMILARITY_THRESHOLD = float(os.environ.get("KB_SIMILARITY_THRESHOLD", "0.85"))
MAX_SIGNATURE_TOKENS = 64
NGRAM_SIZE = 3

# --------------------------------------------------------------------------- #
# Normalization
# --------------------------------------------------------------------------- #

_STOPWORDS = {
    "a", "an", "the", "to", "for", "of", "and", "or", "on", "in", "with",
    "please", "then", "using", "use", "me", "my", "it", "this", "that",
}

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_QUOTED_RE = re.compile(r"(['\"])[^'\"]*\1")
_NUMBER_RE = re.compile(r"\b\d+(\.\d+)?\b")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def normalize_signature(text: str) -> str:
    """Collapse free-form intent text into a stable, comparable form.

    Lowercases, strips quoted literals and numbers (which vary run to run),
    drops stopwords and punctuation, then sorts nothing -- word order is
    meaningful for intent, so only the *tool sequence* is canonicalized.
    """
    if not text:
        return ""
    s = text.lower()
    s = _QUOTED_RE.sub(" ", s)
    s = _UUID_RE.sub(" ", s)
    s = _NUMBER_RE.sub(" ", s)
    tokens = _TOKEN_RE.findall(s)
    tokens = [t for t in tokens if t not in _STOPWORDS]
    return " ".join(tokens[:MAX_SIGNATURE_TOKENS])


def _normalize_tool(name: Any) -> str:
    return str(name or "unknown").strip().lower().replace(" ", "_")


# --------------------------------------------------------------------------- #
# Vector similarity (dependency-free sparse cosine)
# --------------------------------------------------------------------------- #

def _char_ngrams(text: str, n: int = NGRAM_SIZE) -> Counter:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= n:
        return Counter([text]) if text else Counter()
    padded = f" {text} "
    return Counter(padded[i:i + n] for i in range(len(padded) - n + 1))


def _vectorize(text: str) -> Counter:
    """Bag of word unigrams + character 3-grams, tf-weighted."""
    vec = Counter()
    for word in text.split():
        vec[f"w:{word}"] += 1.0
    for gram, count in _char_ngrams(text).items():
        vec[f"c:{gram}"] += 0.5 * count
    return vec


def cosine_similarity(a: Mapping[str, float], b: Mapping[str, float]) -> float:
    """Cosine similarity between two sparse Counter/Mapping vectors."""
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = 0.0
    for key, val in a.items():
        other = b.get(key)
        if other:
            dot += val * other
    if dot == 0.0:
        return 0.0
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


# --------------------------------------------------------------------------- #
# Recipe
# --------------------------------------------------------------------------- #

@dataclass
class Recipe:
    """The reusable distillation of a single completed task."""

    task_signature: str
    tool_call_order: List[str] = field(default_factory=list)
    args_that_worked: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    retries: int = 0
    latency: float = 0.0
    env_versions: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_signature": self.task_signature,
            "tool_call_order": list(self.tool_call_order),
            "args_that_worked": _jsonable(self.args_that_worked),
            "retries": int(self.retries),
            "latency": round(float(self.latency), 4),
            "env_versions": dict(self.env_versions),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Recipe":
        return cls(
            task_signature=str(raw.get("task_signature", "")),
            tool_call_order=[str(t) for t in raw.get("tool_call_order", [])],
            args_that_worked=dict(raw.get("args_that_worked", {}) or {}),
            retries=int(raw.get("retries", 0) or 0),
            latency=float(raw.get("latency", 0.0) or 0.0),
            env_versions=dict(raw.get("env_versions", {}) or {}),
        )


def _jsonable(obj: Any) -> Any:
    try:
        json.dumps(obj