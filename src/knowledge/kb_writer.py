"""
Post-task hooks and knowledge-base maintenance.

`record_task_outcome(task)` fires on every completed task and appends a
structured record to `knowledge/tasks.jsonl`.

`dedupe_and_promote()` runs nightly: it clusters records by
(task_type, prompt_hash) via MinHash, and for any cluster with n >= 3
successes writes a distilled `knowledge/patterns/<task_type>.md` entry
containing the winning prompt template, the tool sequence, and the median
duration.

The knowledge base is capped at KB_MAX_ENTRIES (500) with LRU-by-recency
eviction.

`kb_writer.record(task)` is the automatic Knowledge Base writer. It is
called from the task executor's `finally` block, so it runs at the end of
every task regardless of outcome. It extracts (task_type, tool_sequence,
inputs_hash, duration_ms, outcome) and upserts a JSON entry into
`knowledge/entries.jsonl` with the schema
`{id, created_at, task_signature, strategy, params, result_summary, reuse_count}`.
Entries are deduplicated by `task_signature` (normalised task text + tool
set): a repeat of an existing signature increments `reuse_count` and
refreshes `result_summary` instead of appending a duplicate line.
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

KB_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
TASKS_JSONL = KB_DIR / "tasks.jsonl"
ENTRIES_JSONL = KB_DIR / "entries.jsonl"
PATTERNS_DIR = KB_DIR / "patterns"

KB_MAX_ENTRIES = 500          # cap on tasks.jsonl records
KB_MAX_ENTRIES_TOTAL = 2000   # cap on entries.jsonl entries
MIN_CLUSTER_SIZE = 3          # n >= 3 successes to promote a pattern
MINHASH_NUM_PERM = 128        # permutations for MinHash
MINHASH_BANDS = 32            # LSH bands -> b = n_permm / bands rows per band
MINHASH_JACCARD_THRESHOLD = 0.6

RECORD_FIELDS = (
    "task_id",
    "ts",
    "task_type",
    "normalized_intent",
    "tools_used",
    "prompt_hash",
    "input_tokens",
    "output_tokens",
    "duration_ms",
    "retry_count",
    "success",
    "artifact_path",
    "one_line_summary",
)

ENTRY_FIELDS = (
    "id",
    "created_at",
    "task_signature",
    "strategy",
    "params",
    "result_summary",
    "reuse_count",
)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _ensure_dirs() -> None:
    KB_DIR.mkdir(parents=True, exist_ok=True)
    PATTERNS_DIR.mkdir(parents=True, exist_ok=True)


def _stable_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def compute_prompt_hash(prompt_template: str) -> str:
    """Deterministic hash of a prompt template (whitespace-normalised)."""
    normalised = " ".join((prompt_template or "").split())
    return _stable_hash(normalised)[:16]


def normalize_intent(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    cleaned = "".join(c if c.isalnum() or c.isspace() else " " for c in (text or ""))
    return " ".join(cleaned.split()).lower()


def _inputs_hash(task: Any) -> str:
    """Stable hash of the task's inputs (prompt + payload + arguments)."""
    parts: List[str] = []
    for key in ("prompt", "inputs", "payload", "arguments", "args"):
        val = task.get(key) if isinstance(task, dict) else getattr(task, key, None)
        if val is None:
            continue
        try:
            parts.append(json.dumps(val, sort_keys=True, default=str))
        except (TypeError, ValueError):
            parts.append(str(val))
    return _stable_hash("|".join(parts))[:16] if parts else ""


# ---------------------------------------------------------------------------
# MinHash + LSH
# ---------------------------------------------------------------------------


def _shingles(text: str, k: int = 3) -> set:
    toks = text.split()
    if not toks:
        return {""}
    if len(toks) < k:
        return {" ".join(toks)}
    return {" ".join(toks[i : i + k]) for i in range(len(toks) - k + 1)}


class MinHasher:
    """MinHash signature generator with LSH banding."""

    def __init__(
        self,
        num_perm: int = MINHASH_NUM_PERM,
        bands: int = MINHASH_BANDS,
        seed: int = 0x5EED,
    ) -> None:
        self.num_perm = num_perm
        self.bands = bands
        self.rows = max(1, num_perm // bands)
        self._a = [((seed * 31 + i * 37 + 11) % 2147483647) + 1 for i in range(num_perm)]
        self._b = [((seed * 17 + i * 53 + 7) % 2147483647) + 1 for i in range(num_perm)]
        self._m = (1 << 61) - 1

    def signature(self, text: str) -> List[int]:
        sh = _shingles(text)
        sig = []
        for