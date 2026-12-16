```python
"""Nightly distillation of the completed-task log into the knowledge base.

`distill_successes(tasks)` runs once per night over the day's completed task
log and writes one KB entry per *distinct* task signature, where a signature is
the triple (normalized task template, tool sequence, final artifact hash).

Entries that already exist are not rewritten: their `hit_count` is incremented
and `last_used` is advanced instead. At most 200 *new* entries are created per
night, ranked by signature frequency, so the corpus grows toward a curated
set of recurring shapes rather than a raw log dump.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

MAX_NEW_ENTRIES_PER_NIGHT = 200

ENTRY_FIELDS = (
    "signature",
    "intent",
    "tool_chain",
    "params",
    "duration_ms",
    "outcome",
    "first_seen",
    "hit_count",
    "last_used",
)

# Numbers, UUIDs, hex blobs and timestamps are noise in a task template.
_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_ISO_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_PATH_RE = re.compile(r"(?<![\w.])/(?:[\w.\-]+/)+[\w.\-]+")
_WS_RE = re.compile(r"\s+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_template(intent: str) -> str:
    """Strip instance-specific tokens so 'summarize a.md' and 'summarize b.md'
    collapse to the same template."""
    text = (intent or "").strip()
    text = _ISO_RE.sub("<ts>", text)
    text = _UUID_RE.sub("<uuid>", text)
    text = _HEX_RE.sub("<hex>", text)
    text = _PATH_RE.sub("<path>", text)
    text = _NUMBER_RE.sub("<n>", text)
    text = _WS_RE.sub(" ", text)
    return text.casefold()


def tool_chain(task: Mapping[str, Any]) -> list[str]:
    """Ordered, de-duplicated-adjacent list of tools the task invoked."""
    chain: list[str] = []
    for step in task.get("steps") or task.get("tools") or []:
        name = step.get("tool") if isinstance(step, Mapping) else str(step)
        if name and (not chain or chain[-1] != name):
            chain.append(name)
    return chain


def artifact_hash(task: Mapping[str, Any]) -> str:
    """Content hash of the task's final artifact, or of its payload when the
    task produced no file."""
    artifact = task.get("artifact")
    if artifact:
        payload = artifact if isinstance(artifact, bytes) else str(artifact).encode()
        return hashlib.sha256(payload).hexdigest()[:16]
    return hashlib.sha256(repr(task.get("result", "")).encode()).hexdigest()[:16]


def make_signature(task: Mapping[str, Any]) -> str:
    template = normalize_template(task.get("intent", ""))
    chain = "->".join(tool_chain(task))
    digest = artifact_hash(task)
    return hashlib.sha1(f"{template}|{chain}|{digest}".encode()).hexdigest()[:20]


def _entry(task: Mapping[str, Any], signature: str, seen_at: str) -> dict[str, Any]:
    return {
        "signature": signature,
        "intent": normalize_template(task.get("intent", "")),
        "tool_chain": tool_chain(task),
        "params": dict(task.get("params") or {}),
        "duration_ms": int(task.get("duration_ms") or 0),
        "outcome": task.get("outcome") or "success",
        "first_seen": seen_at,
        "hit_count": 1,
        "last_used": seen_at,
    }


def distill_successes(
    tasks: Iterable[Mapping[str, Any]],
    kb: Mapping[str, Any],
) -> dict[str, Any]:
    """Fold a day's completed tasks into the knowledge base.

    Returns a report of what was created, what was hit, and what was dropped
    by the nightly cap.
    """
    now = _now()
    buckets: dict[str, list[Mapping[str, Any]]] = {}

    for task in tasks:
        if task.get("outcome", "success") != "success":
            continue
        buckets.setdefault(make_signature(task), []).append(task)

    created: list[dict[str, Any]] = []
    hits: list[str] = []
    skipped: list[str] = []

    # Rank by frequency so the cap spends its budget on recurring shapes.
    ranked = sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))

    for signature, group in ranked:
        existing = kb.get(signature)
        if existing is not None:
            existing["hit_count"] = int(existing.get("hit_count", 0)) + len(group)
            existing["last_used"] = max(
                str(existing.get("last_used", "")),
                max(str(t.get("finished_at", now)) for t in group),
            )
            hits.append(signature)
            continue

        if len(created) >= MAX_NEW_ENTRIES_PER_NIGHT:
            skipped.append(signature)
            continue

        entry = _entry(group[0], signature, now)
        entry["hit_count"] = len(group)
        entry["last_used"] = max(str(t.get("finished_at", now)) for t in group)
        kb[signature] = entry
        created.append(entry)

    return {
        "signatures": len(buckets),
        "created": [e["signature"] for e in created],
        "hit": hits,
        "capped": skipped,
        "cap": MAX_NEW_ENTRIES_PER_NIGHT,
        "ran_at": now,
    }
```