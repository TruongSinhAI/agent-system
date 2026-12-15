```python
"""
auto_ingest.py — post-task knowledge capture hook.

Runs after every task completion. Serializes the task's prompt, tool-call
sequence, arguments, and final output into a KnowledgeEntry, deduplicating on
a hash of (task_type + normalized tool_sequence) so that repeated identical
workflows collapse into a single entry with an incrementing `seen_count` and a
rolling average of duration/tokens.

The store is capped at 5000 entries with LRU eviction keyed on `seen_count`
(the least-frequently-seen entries are evicted first).

On top of that legacy store this module also runs an auto-ingest pipeline that
fires after every *successful* task. Each successful task is serialized into a
structured KB record:

    {task_id, intent_signature, tools_used, params, outcome, duration_ms,
     timestamp}

and upserted into the knowledge base keyed by `intent_signature`. The KB is
queried through `lookup()` (hybrid embedding + keyword search) and maintained
by `prune()`. It is wired into the task executor's completion hook so the KB
grows from 0 to ~903 entries/day without manual curation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


MAX_ENTRIES = 5000

# ---------------------------------------------------------------------------
# Auto-ingest tuning knobs
# ---------------------------------------------------------------------------

EMBEDDING_DIM = 256
HYBRID_ALPHA = 0.65          # weight of the embedding term in lookup()
STALE_AFTER_DAYS_DEFAULT = 90
TARGET_ENTRIES_PER_DAY = 903  # observed growth once the hook is wired in
MAX_KB_RECORDS = 400_000      # soft ceiling; prune() is the real reclaimer


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

@dataclass
class KnowledgeEntry:
    task_type: str
    tool_sequence: List[str]
    args_schema: Dict[str, Any]
    duration_ms: float
    token_count: int
    success: bool

    # dedup / aggregation bookkeeping
    dedup_hash: str = ""
    seen_count: int = 1
    prompt: str = ""
    final_output: str = ""
    created_at: float = field(default_factory=time.time)
    last_seen_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# KB record
# ---------------------------------------------------------------------------

@dataclass
class KBRecord:
    """Structured knowledge-base record produced by the auto-ingest pipeline."""

    task_id: str
    intent_signature: str
    tools_used: List[str]
    params: Dict[str, Any]
    outcome: str
    duration_ms: float
    timestamp: float = field(default_factory=time.time)

    # derived / bookkeeping
    prompt: str = ""
    final_output: str = ""
    success: bool = True
    seen_count: int = 1
    embedding: List[float] = field(default_factory=list)
    tokens: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("embedding", None)
        d.pop("tokens", None)
        return d


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def normalize_tool_sequence(tools: Iterable[str]) -> List[str]:
    """Lowercase, strip, and drop empty tool names."""
    return [str(t).strip().lower() for t in tools if str(t).strip()]


def args_schema_of(args: Any) -> Dict[str, Any]:
    """Structural schema of the argument payload (keys + types, no values)."""
    if isinstance(args, dict):
        return {k: type(v).__name__ for k, v in sorted(args.items())}
    if isinstance(args, (list, tuple)):
        return {"_len": len(args), "_types": [type(a).__name__ for a in args]}
    return {"_type": type(args).__name__}


def dedup_hash_of(task_type: str, tool_sequence: Sequence[str]) -> str:
    payload = task_type.strip().lower() + "|" + "->".join(tool_sequence)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def tokenize(text: str) -> List[str]:
    """Lowercase word/number tokens; used for both embedding and keywords."""
    return _TOKEN_RE.findall(str(text).lower())


def intent_signature_of(task_type: str, prompt: str,
                        tool_sequence: Sequence[str]) -> str:
    """Stable signature for a workflow: task type + top prompt terms + tools."""
    stem = " ".join(tokenize(prompt)[:24])
    payload = f"{task_type.strip().lower()}|{stem}|{'->'.join(tool_sequence)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def embed(text: str) -> List[float]:
    """Deterministic feature-hashing embedding (no external deps)."""
    vec = [0.0] * EMBEDDING_DIM
    for tok in tokenize(text):
        h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
        vec[h % EMBEDDING_DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def keyword_score(query_tokens: Sequence[str],
                  doc_tokens: Sequence[str]) -> float:
    """Jaccard overlap over unigrams + bigrams."""
    if not query_tokens or not doc_tokens:
        return 0.0
    q = set(query_tokens) | {f"{a}_{b}" for a, b in zip