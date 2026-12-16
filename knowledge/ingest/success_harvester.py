"""Automatic knowledge-writeback pipeline.

Runs after every completed task. Each task trace is normalized, clustered
against prior successful tasks, and distilled into a knowledge entry when the
cluster holds >= 3 similar prior successes. Entries are appended to
knowledge/entries/*.jsonl, deduplicated by trigger_signature hash, and
promoted to 'canonical' after 10 confirmations or marked 'decayed' after 30
days without a match.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

KNOWLEDGE_DIR = Path("knowledge")
ENTRIES_DIR = KNOWLEDGE_DIR / "entries"
INDEX_PATH = KNOWLEDGE_DIR / "index.json"

MIN_CLUSTER_SIZE = 3
CANONICAL_CONFIRMATIONS = 10
DECAY_DAYS = 30
SIMILARITY_THRESHOLD = 0.8
ENTRY_SCHEMA_VERSION = 1


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------


@dataclass
class KnowledgeEntry:
    pattern_id: str
    trigger_signature: str
    winning_strategy: str
    avg_duration: float
    confidence: float
    sample_task_ids: list[str] = field(default_factory=list)
    confirmations: int = 1
    status: str = "active"  # active | canonical | decayed
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    last_matched_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "KnowledgeEntry":
        return cls(**json.loads(raw))


# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------


def _stable(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _shape(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ",".join(sorted(_shape(v) for v in value.values())) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + (_shape(value[0]) if value else "") + "]"
    return type(value).__name__


def normalize_trace(trace: dict[str, Any]) -> dict[str, Any]:
    """Reduce a raw task trace to comparable, low-cardinality fields."""
    tool_calls = sorted(
        (
            {
                "tool": str(c.get("tool", "")).strip().lower(),
                "param_keys": sorted(str(k) for k in (c.get("params") or {})),
                "duration_ms": int(c.get("duration_ms", 0)),
            }
            for c in trace.get("tool_calls", [])
        ),
        key=lambda c: (c["tool"], _stable(c["param_keys"])),
    )
    return {
        "task_type": str(trace.get("task_type", "unknown")).strip().lower(),
        "tool_calls": tool_calls,
        "duration_ms": int(trace.get("duration_ms", 0)),
        "output_shape": _shape(trace.get("output")),
        "success": bool(trace.get("success", False)),
        "task_id": str(trace.get("task_id", "")),
    }


def trigger_signature(norm: dict[str, Any]) -> str:
    """Deterministic hash over the normalized trigger surface."""
    payload = _stable(
        {
            "task_type": norm["task_type"],
            "tools": [c["tool"] for c in norm["tool_calls"]],
            "param_keys": [c["param_keys"] for c in norm["tool_calls"]],
            "output_shape": norm["output_shape"],
        }
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# Similarity / clustering
# --------------------------------------------------------------------------


def similarity(a: dict[str, Any], b: dict[str, Any]) -> float:
    if a["task_type"] != b["task_type"] or a["output_shape"] != b["output_shape"]:
        return 0.0
    ta = {c["tool"] for c in a["tool_calls"]}
    tb = {c["tool"] for c in b["tool_calls"]}
    if not ta or not tb:
        return 0.0
    tool_jaccard = len(ta & tb) / len(ta | tb)
    pa = {frozenset(c["param_keys"]) for c in a["tool_calls"]}
    pb = {frozenset(c["param_keys"]) for c in b["tool_calls"]}
    param_jaccard = len(pa & pb) / len(pa | pb) if (pa or pb) else 1.0
    return 0.6 * tool_jaccard + 0.4 * param_jaccard


def match_cluster(
    norm: dict[str, Any], entries: Sequence[KnowledgeEntry], traces: dict[str, dict]
) -> list[KnowledgeEntry]:
    sig = trigger_signature(norm)
    hits = [e for e in entries if e.trigger_signature == sig]
    if len(hits) >= MIN_CLUSTER_SIZE:
        return hits
    return [
        e
        for e in entries
        if similarity(
            norm, traces.get(e.sample_task_ids[0], {})
        )
        >= SIMILARITY_THRESHOLD
        for _ in (0,)
    ]


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------


class KnowledgeStore:
    def __init__(self, entries_dir: Path = ENTRIES_DIR) -> None:
        self.entries_dir = entries_dir
        self.entries_dir.mkdir(parents=True, exist_ok=True)

    def load(self) -> list[KnowledgeEntry]:
        out: list[KnowledgeEntry] = []
        for path in sorted(self.entries_dir.glob("*.jsonl")):
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        out.append(KnowledgeEntry.from_json(line))
        return out

    def shard(self, signature: str) -> Path:
        return self.entries_dir / f"{signature[:2]}.jsonl"

    def append(self, entry: KnowledgeEntry) -> None:
        with self.shard(entry.trigger_signature).open("a", encoding="utf-8") as fh:
            fh.write(entry.to_json() + "\n")

    def rewrite(self, entry: KnowledgeEntry) -> None:
        path = self.shard(entry.trigger_signature)
        lines = [
            ln
            for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and json.loads(ln)["pattern_id"] != entry.pattern_id
        ]
        lines.append(entry.to_json())
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------


class KnowledgeWriteback:
    def __init__(self, store: KnowledgeStore | None = None) -> None:
        self.store = store or KnowledgeStore()
        self.entries: list[KnowledgeEntry] = self.store.load()
        self.by_signature: dict[str, KnowledgeEntry] = {}
        for e in self.entries:
            self.by_signature.setdefault(e.trigger_signature, e)

    def on_task_complete(self, trace: dict[str, Any]) -> KnowledgeEntry | None:
        if not trace.get("success"):
            return None
        norm = normalize_trace(trace)
        sig = trigger_signature(norm)
        cluster = match_cluster(norm, self.entries, {})

        if len(cluster) < MIN_CLUSTER_SIZE:
            return None

        existing = self.by_signature.get(sig)
        if existing is not None:
            return self._confirm(existing, trace, norm)
        return self._distill(sig, norm, cluster)

    def _distill(
        self, sig: str, norm: dict[str, Any], cluster: Sequence[