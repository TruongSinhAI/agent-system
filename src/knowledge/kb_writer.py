```python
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
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import time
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
PATTERNS_DIR = KB_DIR / "patterns"

KB_MAX_ENTRIES = 500          # cap on tasks.jsonl records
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
        for i in range(self.num_perm):
            h = min(
                ((self._a[i] * self._hash_token(t) + self._b[i]) & self._m) for t in sh
            )
            sig.append(h)
        return sig

    def _hash_token(self, token: str) -> int:
        return int(hashlib.md5(token.encode("utf-8")).hexdigest()[:15], 16)

    def bands_of(self, sig: Sequence[int]) -> List[Tuple[int, Tuple[int, ...]]]:
        return [
            (b, tuple(sig[b * self.rows : (b + 1) * self.rows]))
            for b in range(self.bands)
        ]


def jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ---------------------------------------------------------------------------
# Record store (append-only JSONL with LRU-by-recency cap)
# ---------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    ts: str
    task_type: str
    normalized_intent: str
    tools_used: List[str]
    prompt_hash: str
    input_tokens: int
    output_tokens: int
    duration_ms: int
    retry_count: int
    success: bool
    artifact_path: Optional[str]
    one_line_summary: str
    prompt_template: str = ""

    def to_json(self) -> Dict[str, Any]:
        d = {f: getattr(self, f) for f in RECORD_FIELDS}
        if self.prompt_template:
            d["prompt_template"] = self.prompt_template
        return d

    @classmethod
    def from_json(cls, d: Dict[str, Any]) -> "TaskRecord":
        return cls(
            task_id=d.get("task_id", ""),
            ts=d.get("ts", ""),
            task_type=d.get("task_type", "unknown"),
            normalized_intent=d.get("normalized_intent", ""),
            tools_used=list(d.get("tools_used") or []),
            prompt_hash=d.get("prompt_hash", ""),
            input_tokens=int(d.get("input_tokens") or 0),
            output_tokens=int(d.get("output_tokens") or 0),
            duration_ms=int(d.get("duration_ms") or 0),
            retry_count=int(d.get("retry_count") or 0),
            success=bool(d.get("success")),
            artifact_path=d.get("artifact_path"),
            one_line_summary=d.get("one_line_summary", ""),
            prompt_template=d.get("prompt_template", ""),
        )


def _read_all_records() -> List[TaskRecord]:
    if not TASKS_JSONL.exists():
        return []
    out: List[TaskRecord] = []
    with TASKS_JSONL.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(TaskRecord.from_json(json.loads(line)))
            except json.JSONDecodeError:
                continue
    return out


def _write_all_records(records: Iterable[TaskRecord]) -> None:
    _ensure_dirs()
    tmp = TASKS_JSONL.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r.to_json(), ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(TASKS_JSONL)


def _evict_lru(records: List[TaskRecord], cap: int = KB_MAX_ENTRIES) -> List[TaskRecord]:
    """Keep the `cap` most recent records by `ts` (LRU-by-recency eviction)."""
    if len(records) <= cap:
        return records
    ordered = sorted(records, key=lambda r: r.ts, reverse=True)
    return ordered[:cap]


# ---------------------------------------------------------------------------
# Hook: record_task_outcome
# ---------------------------------------------------------------------------


def record_task_outcome(task: Any) -> Dict[str, Any]:
    """Append a structured record for a completed task.

    `task` may be a dict or an object exposing the same attributes.
    Returns the record that was written.
    """

    def get(name: str, default: Any = None) -> Any:
        if isinstance(task, dict):