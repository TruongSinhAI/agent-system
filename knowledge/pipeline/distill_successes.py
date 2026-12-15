```python
"""
Nightly distillation job for the task ledger.

Scans the last 24h of successful runs, groups them by
(task_type, tool_chain, input_signature), and emits a KB entry for any
group with >= 3 occurrences.

Each KB entry stores:
  - pattern signature
  - canonical parameter set
  - average duration
  - token cost
  - provenance list of task_ids

Constraints:
  - at most 20 new entries per night
  - dedupe by cosine similarity > 0.92 against existing entries
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

LOOKBACK = timedelta(hours=24)
MIN_GROUP_SIZE = 3
MAX_NEW_ENTRIES_PER_NIGHT = 20
DEDUPE_COSINE_THRESHOLD = 0.92
VECTOR_DIM = 256


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRun:
    task_id: str
    task_type: str
    tool_chain: tuple[str, ...]
    input_signature: str
    params: dict
    duration_s: float
    token_cost: int
    finished_at: datetime
    ok: bool


@dataclass
class KBEntry:
    signature: str
    canonical_params: dict
    avg_duration_s: float
    token_cost: int
    provenance: list[str] = field(default_factory=list)
    vector: tuple[float, ...] = ()


# --------------------------------------------------------------------------
# Feature helpers
# --------------------------------------------------------------------------


def _hash_to_vector(text: str, dim: int = VECTOR_DIM) -> tuple[float, ...]:
    """Deterministic bag-of-triples hashing into a unit L2 vector."""
    counts = [0.0] * dim
    for i in range(0, max(1, len(text)) - 2, 1):
        bucket = int(hashlib.blake2b(text[i : i + 3].encode(), digest_size=4).hexdigest(), 16) % dim
        counts[bucket] += 1.0
    norm = math.sqrt(sum(c * c for c in counts)) or 1.0
    return tuple(c / norm for c in counts)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(n))
    na = math.sqrt(sum(x * x for x in a[:n])) or 1.0
    nb = math.sqrt(sum(x * x for x in b[:n])) or 1.0
    return dot / (na * nb)


def canonical_params(params: dict) -> dict:
    """Collapse a parameter set to its stable, order-independent form."""
    return {k: params[k] for k in sorted(params) if params[k] not in (None, "", [])}


# --------------------------------------------------------------------------
# Job
# --------------------------------------------------------------------------


def scan_last_24h(ledger: Iterable[TaskRun], now: datetime) -> list[TaskRun]:
    cutoff = now - LOOKBACK
    return [
        r
        for r in ledger
        if r.ok and r.finished_at >= cutoff and r.finished_at <= now
    ]


def group_runs(runs: Sequence[TaskRun]) -> dict[tuple[str, str, str], list[TaskRun]]:
    groups: dict[tuple[str, str, str], list[TaskRun]] = defaultdict(list)
    for r in runs:
        key = (r.task_type, "|".join(r.tool_chain), r.input_signature)
        groups[key].append(r)
    return groups


def build_entry(key: tuple[str, str, str], runs: Sequence[TaskRun]) -> KBEntry:
    task_type, tool_chain, input_signature = key
    signature = hashlib.blake2b(
        f"{task_type}::{tool_chain}::{input_signature}".encode(), digest_size=16
    ).hexdigest()

    # Canonical parameter set: intersection of keys, most common value per key.
    common_keys = set.intersection(*[set(r.params) for r in runs]) if runs else set()
    canonical: dict = {}
    for k in sorted(common_keys):
        values = [r.params[k] for r in runs]
        canonical[k] = max(set(map(repr, values)), key=values.count) if values else None

    avg_duration = sum(r.duration_s for r in runs) / len(runs)
    token_cost = sum(r.token_cost for r in runs)

    return KBEntry(
        signature=signature,
        canonical_params=canonical,
        avg_duration_s=round(avg_duration, 3),
        token_cost=token_cost,
        provenance=[r.task_id for r in runs],
        vector=_hash_to_vector(signature),
    )


def is_duplicate(entry: KBEntry, existing: Sequence[KBEntry]) -> bool:
    return any(
        cosine(entry.vector, e.vector) > DEDUPE_COSINE_THRESHOLD for e in existing
    )


def distill_nightly(
    ledger: Iterable[TaskRun],
    kb: list[KBEntry],
    now: datetime | None = None,
) -> list[KBEntry]:
    now = now or datetime.now(timezone.utc)
    runs = scan_last_24h(ledger, now)
    groups = group_runs(runs)

    candidates = [
        build_entry(key, rs)
        for key, rs in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0]))
        if len(rs) >= MIN_GROUP_SIZE
    ]

    new_entries: list[KBEntry] = []
    for entry in candidates:
        if len(new_entries) >= MAX_NEW_ENTRIES_PER_NIGHT:
            break
        if is_duplicate(entry, kb + new_entries):
            continue
        new_entries.append(entry)

    kb.extend(new_entries)
    return new_entries
```