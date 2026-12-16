```python
"""kb.distill — automatic post-task knowledge distillation.

Pipeline
--------
1. After every successful task, ``record_task_success`` computes a signature
   from (task_type, normalized tool-call sequence, entity set) and appends it to
   the hit log.
2. When a signature has been observed >= 3 times, a candidate knowledge entry is
   emitted with the winning (most frequent) tool-call sequence plus the
   parameters that produced success, and queued in ``knowledge/inbox.jsonl``
   with confidence 0.6.
3. A nightly job promotes inbox entries to confidence >= 0.85 when they are
   confirmed by 2 subsequent successes and never contradicted, and
   demotes/discards entries whose hit_count == 0 after 30 days.

CLI
---
    kb distill --since 7d --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

KNOWLEDGE_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
HIT_LOG = KNOWLEDGE_DIR / "hits.jsonl"
INBOX = KNOWLEDGE_DIR / "inbox.jsonl"
CORPUS = KNOWLEDGE_DIR / "entries.jsonl"

SIGNATURE_MIN_HITS = 3          # emit a candidate after 3 observations
PROMOTE_CONFIDENCE = 0.85       # confidence after 2 confirming successes
PROMOTE_CONFIRMATIONS = 2       # subsequent successes required
CONTRADICTION_KILLS = True      # a contradiction blocks promotion
STALE_DAYS = 30                 # discard zero-hit entries after 30 days
DEFAULT_SINCE = "7d"

# ---------------------------------------------------------------------------
# Signature computation
# ---------------------------------------------------------------------------

_ENTITY_RE = re.compile(r"\b([A-Z][A-Za-z0-9_\-]{2,}|\d{3,})\b")
_STOP_ENTITIES = frozenset({"The", "This", "That", "True", "False", "None", "NULL"})


def normalize_tool_call(call: dict[str, Any]) -> str:
    """Reduce a tool call to a stable, parameter-agnostic token.

    Volatile fields (ids, timestamps, paths, free text) are dropped so that two
    structurally identical calls collapse to the same token.
    """
    name = str(call.get("tool") or call.get("name") or "unknown")
    params = call.get("params") or call.get("arguments") or {}
    keys = sorted(k for k in params if not _VOLATILE.match(k))
    return f"{name}({','.join(keys)})"


_VOLATILE = re.compile(
    r"(id|uuid|ts|timestamp|time|date|nonce|token|url|path|file|query|text)$",
    re.I,
)


def extract_entities(text: str) -> frozenset[str]:
    return frozenset(
        m.group(1) for m in _ENTITY_RE.finditer(text or "") if m.group(1) not in _STOP_ENTITIES
    )


def compute_signature(
    task_type: str,
    tool_calls: Sequence[dict[str, Any]],
    entities: Iterable[str] = (),
) -> str:
    """signature = task_type + normalized tool-call sequence + entity set."""
    seq = "|".join(normalize_tool_call(c) for c in tool_calls)
    ents = ",".join(sorted(set(entities)))
    return f"{task_type}::{seq}::{ents}"


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass
class TaskResult:
    task_type: str
    tool_calls: list[dict[str, Any]]
    success_params: dict[str, Any] = field(default_factory=dict)
    entities: frozenset[str] = field(default_factory=frozenset)
    ok: bool = True
    ts: float = field(default_factory=time.time)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _append(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, sort_keys=True, default=str) + "\n")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


# ---------------------------------------------------------------------------
# Post-task distillation worker
# ---------------------------------------------------------------------------


def record_task_success(result: TaskResult) -> dict[str, Any] | None:
    """Hook called after each successful task.

    Returns the emitted candidate entry, or None if the signature is not yet
    hot enough.
    """
    if not result.ok:
        return None

    sig = compute_signature(result.task_type, result.tool_calls, result.entities)
    _append(
        HIT_LOG,
        {
            "signature": sig,
            "task_type": result.task_type,
            "tool_calls": [normalize_tool_call(c) for c in result.tool_calls],
            "success_params": result.success_params,
            "entities": sorted(result.entities),
            "ts": result.ts,
        },
    )

    hits = [h for h in _read_jsonl(HIT_LOG) if h["signature"] == sig]
    if len(hits) < SIGNATURE_MIN_HITS:
        return None

    winning_seq = Counter(tuple(h["tool_calls"]) for h in hits).most_common(1)[0][0]
    params = hits[-1]["success_params"]

    entry = {
        "id": f"kb-{abs(hash(sig)) % 10**12:012d}",
        "signature": sig,
        "task_type": result.task_type,
        "tool_sequence": list(winning_seq),
        "success_params": params,
        "entities": sorted(result.entities),
        "confidence": 0.6,
        "hit_count": len(hits),
        "confirmations": 0,
        "contradicted": False,
        "status": "inbox",
        "created_at": _now().isoformat(),
        "updated_at": _now().isoformat(),
    }
    _append(INBOX, entry)
    return entry


def record_contradiction(signature: str) -> None:
    """Mark an inbox/corpus entry as contradicted (blocks promotion)."""
    for path in (INBOX, CORPUS):
        rows = _read_jsonl(path)
        changed = False
        for row in rows:
            if row.get("signature") == signature and not row.get("contradicted"):
                row["contradicted"] = True
                row["updated_at"] = _now().isoformat()
                changed = True
        if changed:
            _rewrite(path, rows)


# ---------------------------------------------------------------------------
# Nightly promotion / demotion job
# ---------------------------------------------------------------------------


def nightly_job() -> dict[str, int]:
    stats = {"promoted": 0, "demoted": 0, "discarded": 0}
    inbox = _read_jsonl(INBOX)
    keep: list[dict[str, Any]] = []
    cutoff = _now() - timedelta(days=STALE_DAYS)

    for row in inbox:
        if row.get("contradicted") and CONTRADICTION_KILLS:
            row["status"] = "discarded"
            stats["discarded"] += 1
            continue

        if row.get("confirmations", 0) >= PROMOTE_CONFIRMATIONS:
            row["confidence"] = max(row["confidence"], PROMOTE_CONFIDENCE)
            row["status"] = "promoted"
            row["updated_at"] = _now().isoformat()
