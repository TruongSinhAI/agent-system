```python
"""`knowledge` CLI command group.

Provides four subcommands:

    knowledge list      inspect stored knowledge entries
    knowledge curate    cluster recent traces, propose entries, flag merges/decay
    knowledge apply     manually promote a single successful trace
    knowledge export    dump the knowledge base for portability

`knowledge curate` is also wired into the nightly maintenance job so that
near-duplicate merges and low-hit decay happen without human intervention.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

#: Cosine similarity above which two candidate entries are considered
#: near-duplicates and flagged for merge.
MERGE_COSINE_THRESHOLD = 0.88

#: An entry with fewer than this many hits over the decay window is flagged.
DECAY_MIN_HITS = 3

#: Rolling window (days) used for the low-hit decay check.
DECAY_WINDOW_DAYS = 30

#: Traces newer than this are considered "recent" by the curator.
RECENT_TRACE_WINDOW_DAYS = 14

SORT_KEYS = ("hits", "confidence", "stale")

EXPORT_FORMATS = ("json", "md")


# ---------------------------------------------------------------------------
# Storage / model shims
# ---------------------------------------------------------------------------
# These thin adapters isolate the CLI from the concrete persistence layer.
# Replace the bodies with real store calls when wiring into the service.

@dataclass
class KnowledgeEntry:
    entry_id: str
    task_class: str
    text: str
    embedding: Sequence[float]
    hits: int = 0
    confidence: float = 0.0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_hit_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    archived: bool = False
    source_trace: str | None = None


def load_entries(store=None) -> list[KnowledgeEntry]:
    """Return all non-archived knowledge entries."""
    if store is None:
        return []
    return list(store.entries)


def load_traces(since: datetime, store=None) -> list[dict]:
    """Return traces recorded at or after `since`."""
    if store is None:
        return []
    return [t for t in store.traces if datetime.fromisoformat(t["ts"]) >= since]


def get_trace(trace_id: str, store=None) -> dict | None:
    if store is None:
        return None
    return next((t for t in store.traces if t["id"] == trace_id), None)


def save_entries(entries: Iterable[KnowledgeEntry], store=None) -> None:
    if store is None:
        return
    store.entries = list(entries)


def append_audit(action: str, detail: dict, store=None) -> None:
    if store is None:
        return
    store.audit.append({"action": action, "detail": detail,
                        "ts": datetime.now(timezone.utc).isoformat()})


# ---------------------------------------------------------------------------
# Vector helpers
# ---------------------------------------------------------------------------

def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def days_since(ts: datetime, now: datetime | None = None) -> float:
    now = now or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds() / 86400.0


# ---------------------------------------------------------------------------
# Curator
# ---------------------------------------------------------------------------

@dataclass
class Proposal:
    task_class: str
    text: str
    trace_ids: list[str]
    confidence: float


@dataclass
class CurationReport:
    proposals: list[Proposal] = field(default_factory=list)
    merges: list[tuple[str, str, float]] = field(default_factory=list)
    decay: list[str] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.proposals or self.merges or self.decay or self.archived)


def cluster_traces(traces: Sequence[dict], threshold: float = 0.75) -> list[list[dict]]:
    """Single-pass greedy clustering of traces by embedding cosine similarity."""
    clusters: list[list[dict]] = []
    centroids: list[list[float]] = []
    for trace in traces:
        vec = trace.get("embedding") or []
        best, best_sim = -1, -1.0
        for idx, centroid in enumerate(centroids):
            sim = cosine(vec, centroid)
            if sim > best_sim:
                best, best_sim = idx, sim
        if best >= 0 and best_sim >= threshold:
            clusters[best].append(trace)
            n = len(clusters[best])
            centroids[best] = [
                (c * (n - 1) + v) / n for c, v in zip(centroids[best], vec)
            ]
        else:
            clusters.append([trace])
            centroids.append(list(vec))
    return clusters


def propose_from_cluster(cluster: Sequence[dict]) -> Proposal | None:
    if not cluster:
        return None
    successes = [t for t in cluster if t.get("outcome") == "success"]
    if len(successes) < 2:
        return None
    task_class = successes[0].get("task_class", "general")
    votes: dict[str, int] = defaultdict(int)
    for t in successes:
        votes[t.get("summary", "").strip()] += 1
    text, count = max(votes.items(), key=lambda kv: kv[1])
    if not text:
        return None
    return Proposal(
        task_class=task_class,
        text=text,
        trace_ids=[t["id"] for t in successes],
        confidence=round(count / len(successes), 4),
    )


def curate(
    store=None,
    dry_run: bool = True,
    now: datetime | None = None,
) -> CurationReport:
    """Cluster recent traces, flag merges and decay, optionally apply changes.

    When ``dry_run`` is True the report is returned for review and the store is
    left untouched. Otherwise proposals are inserted and flagged entries are
    merged or decayed/archived in place.
    """
    now = now or datetime.now(timezone.utc)
    report = CurationReport()

    entries = load_entries(store)
    recent = load_traces(
        since=now - timedelta(days=RECENT_TRACE_WINDOW_DAYS), store=store
    )

    # 1. Proposals from clustering recent successful traces.
    for cluster in cluster_traces(recent):
        proposal = propose_from_cluster(cluster)
        if proposal is None:
            continue
        report.proposals.append(proposal)

    # 2. Near-duplicate detection against existing entries -> merge candidates.
    for i, a in enumerate(entries):
        for b in entries[i + 1:]:
            if a.archived or b.archived:
                continue
            sim = cosine(a.embedding, b.embedding)
            if sim > MERGE_COSINE_THRESHOLD:
                keep, drop = (a, b) if a.hits >= b.hits else (b, a)
                report.merges.append((keep.entry_id, drop.entry_id, round(sim, 4)))

    # 3. Low-hit decay -> archive candidates.
    cutoff = now - timedelta(days=DECAY_WINDOW_DAYS)
    for entry in entries:
        if entry.archived:
            continue
        recent_hits = entry.hits if entry.last_hit_at >= cutoff else 0
        if recent_hits < DECAY_MIN_HITS:
            report.decay.append(entry.entry_id)

   