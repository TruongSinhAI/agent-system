"""ConsolidatorAgent — weekly knowledge-base consolidation.

Usage:
    consolidate run --window 7d
    consolidate report

`run` clusters KB entries by embedding similarity, merges near-duplicates into a
single canonical entry carrying `seen_count` plus `first_seen`/`last_seen`, flags
contradicting pairs, and promotes any cluster whose `seen_count >= 3` into a
candidate rule appended to `prompts/candidate_rules.md` with a diff-style summary
for human approval. `report` lists merges, contradictions, and proposed
promotions.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
from typing import Iterable, Sequence

KB_PATH = os.environ.get("KB_PATH", "kb/entries.jsonl")
CANDIDATE_RULES_PATH = os.environ.get(
    "CANDIDATE_RULES_PATH", "prompts/candidate_rules.md"
)
STATE_PATH = os.environ.get("CONSOLIDATOR_STATE", ".consolidator/state.json")

SIMILARITY_THRESHOLD = 0.88
CONTRADICTION_THRESHOLD = 0.70
PROMOTION_SEEN_COUNT = 3
DEFAULT_WINDOW = "7d"


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    id: str
    text: str
    embedding: list[float]
    claims: list[str] = field(default_factory=list)
    created_at: str = ""
    seen_count: int = 1
    first_seen: str = ""
    last_seen: str = ""
    merged_from: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict) -> "Entry":
        created = raw.get("created_at") or raw.get("first_seen") or ""
        return cls(
            id=raw["id"],
            text=raw.get("text", ""),
            embedding=list(raw.get("embedding", [])),
            claims=list(raw.get("claims", [])),
            created_at=created,
            seen_count=int(raw.get("seen_count", 1)),
            first_seen=raw.get("first_seen") or created,
            last_seen=raw.get("last_seen") or created,
            merged_from=list(raw.get("merged_from", [])),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "embedding": self.embedding,
            "claims": self.claims,
            "created_at": self.created_at,
            "seen_count": self.seen_count,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "merged_from": self.merged_from,
        }


@dataclass
class Cluster:
    canonical: Entry
    members: list[Entry]
    seen_count: int

    @property
    def size(self) -> int:
        return len(self.members)


@dataclass
class Contradiction:
    left_id: str
    right_id: str
    score: float
    left_claim: str
    right_claim: str


@dataclass
class Promotion:
    cluster_id: str
    rule_text: str
    diff: str
    seen_count: int


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_window(window: str) -> timedelta:
    window = (window or DEFAULT_WINDOW).strip().lower()
    units = {"d": "days", "h": "hours", "w": "weeks", "m": "minutes"}
    if window[-1] in units:
        return timedelta(**{units[window[-1]]: int(window[:-1])})
    return timedelta(days=7)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def read_entries(path: str) -> list[Entry]:
    if not os.path.exists(path):
        return []
    entries: list[Entry] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            entries.append(Entry.from_dict(json.loads(line)))
    return entries


def write_entries(path: str, entries: Iterable[Entry]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry.to_dict(), sort_keys=True) + "\n")


# --------------------------------------------------------------------------- #
# Clustering / merging
# --------------------------------------------------------------------------- #
def cluster_entries(entries: list[Entry]) -> list[Cluster]:
    """Greedy single-pass clustering by cosine similarity."""
    clusters: list[Cluster] = []
    for entry in entries:
        target = None
        for cluster in clusters:
            if cosine(entry.embedding, cluster.canonical.embedding) >= SIMILARITY_THRESHOLD:
                target = cluster
                break
        if target is None:
            stamp = entry.first_seen or entry.created_at or now_iso()
            clusters.append(
                Cluster(
                    canonical=Entry(
                        id=entry.id,
                        text=entry.text,
                        embedding=entry.embedding,
                        claims=list(entry.claims),
                        created_at=entry.created_at,
                        seen_count=entry.seen_count,
                        first_seen=stamp,
                        last_seen=entry.last_seen or stamp,
                    ),
                    members=[entry],
                    seen_count=entry.seen_count,
                )
            )
        else:
            target.members.append(entry)
            target.seen_count += entry.seen_count
    return clusters


def merge_cluster(cluster: Cluster) -> Entry:
    canonical = cluster.canonical
    for member in cluster.members:
        if member.id == canonical.id:
            continue
        canonical.merged_from.append(member.id)
        for claim in member.claims:
            if claim not in canonical.claims:
                canonical.claims.append(claim)
        canonical.first_seen = min(
            filter(None, [canonical.first_seen, member.first_seen, member.created_at]),
            default=canonical.first_seen,
        )
        canonical.last_seen = max(
            [canonical.last_seen, member.last_seen, member.created_at],
            default=canonical.last_seen,
        )
    canonical.seen_count = cluster.seen_count
    return canonical


def find_contradictions(entries: list[Entry]) -> list[Contradiction]:
    """Flag pairs whose claims are similar but asserted in opposition."""
    found: list[Contradiction] = []
    for i, left in enumerate(entries):
        for right in entries[i + 1 :]:
            for lc in left.claims:
                for rc in right.claims:
                    score = cosine(_claim_vector(lc), _claim_vector(rc))
                    if score >= CONTRADICTION_THRESHOLD and _opposed(lc, rc):
                        found.append(
                            Contradiction(
                                left_id=left.id,
                                right_id=right.id,
                                score=round(score, 4),
                                left_claim=lc,
