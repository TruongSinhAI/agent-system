"""agent.kb.audit — knowledge-base health audit CLI.

Usage:
    agent kb audit [--since 7d] [--kb PATH] [--threshold 0.9]
                   [--stale-days 30] [--min-coverage 50] [--json]

Prints:
  * total entries
  * entries by category
  * stale entries (not retrieved in the last --stale-days, default 30)
  * duplicate / near-duplicate clusters (cosine similarity > --threshold)
  * coverage gaps (task signatures with zero matching KB entry)
  * recommended top-10 signatures to seed

Exits 1 when coverage is below --min-coverage (default 50) so the command can
gate CI jobs or cron runs.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_KB_PATH = os.environ.get("AGENT_KB_PATH", ".agent/kb.jsonl")
DEFAULT_THRESHOLD = 0.9
DEFAULT_STALE_DAYS = 30
DEFAULT_MIN_COVERAGE = 50.0
TOP_N_SEEDS = 10

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------- #
# duration parsing
# --------------------------------------------------------------------------- #
def parse_duration(text: str) -> timedelta:
    """Parse '7d', '36h', '500m', '2w', '90s' or a bare integer (days)."""
    match = _DURATION_RE.match(text or "")
    if match:
        return timedelta(seconds=int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()])
    try:
        return timedelta(days=int(text))
    except (TypeError, ValueError):
        raise SystemExit(f"invalid duration: {text!r} (use e.g. 7d, 36h, 2w)")


# --------------------------------------------------------------------------- #
# text helpers
# --------------------------------------------------------------------------- #
def tokenize(text: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t]


def vectorise(text: str) -> Dict[str, float]:
    """Hash-free bag-of-words TF vector; stable across runs within one process."""
    vec: Dict[str, float] = defaultdict(float)
    for tok in tokenize(text):
        vec[tok] += 1.0
    return vec


def cosine(a: Dict[str, float], b: Dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    dot = sum(w * b.get(tok, 0.0) for tok, w in a.items())
    if dot <= 0.0:
        return 0.0
    na = math.sqrt(sum(w * w for w in a.values()))
    nb = math.sqrt(sum(w * w for w in b.values()))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def signature_of(text: str) -> str:
    """Normalised task signature: sorted unique content tokens, truncated."""
    toks = sorted(set(tokenize(text)))
    return " ".join(toks[:8]) if toks else "<empty>"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# data model
# --------------------------------------------------------------------------- #
@dataclass
class KBEntry:
    entry_id: str
    text: str
    category: str = "uncategorized"
    created_at: Optional[datetime] = None
    last_retrieved_at: Optional[datetime] = None
    retrieval_count: int = 0
    vector: Dict[str, float] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict) -> "KBEntry":
        text = raw.get("text") or raw.get("body") or ""
        return cls(
            entry_id=str(raw.get("id") or raw.get("entry_id") or ""),
            text=text,
            category=str(raw.get("category") or "uncategorized"),
            created_at=parse_ts(str(raw.get("created_at") or "")),
            last_retrieved_at=parse_ts(str(raw.get("last_retrieved_at") or raw.get("last_used") or "")),
            retrieval_count=int(raw.get("retrieval_count") or raw.get("uses") or 0),
            vector=vectorise(text),
        )


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def load_kb(path: str) -> List[KBEntry]:
    if not os.path.exists(path):
        return []
    entries: List[KBEntry] = []
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warning: {path}:{lineno}: skipping malformed line ({exc})", file=sys.stderr)
                continue
            entries.append(KBEntry.from_dict(raw))
    return entries


def load_signatures(path: Optional[str]) -> List[str]:
    if not path or not os.path.exists(path):
        return []
    sigs: List[str] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#"):
                sigs.append(signature_of(line))
    return sigs


# --------------------------------------------------------------------------- #
# analysis
# --------------------------------------------------------------------------- #
def entries_by_category(entries: Sequence[KBEntry]) -> Counter:
    return Counter(e.category for e in entries)


def stale_entries(entries: Sequence[KBEntry], stale_days: int, ref: datetime) -> List[KBEntry]:
    cutoff = ref - timedelta(days=stale_days)
    stale = []
    for e in entries:
        last = e.last_retrieved_at or e.created_at
        if last is None or last < cutoff:
            stale.append(e)
    return stale


def near_duplicate_clusters(
    entries: Sequence[KBEntry], threshold: float
) -> List[Tuple[float, List[KBEntry]]]:
    """Union-find clustering of entries whose cosine similarity exceeds threshold."""
    n = len(entries)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            if cosine(entries[i].vector, entries[j].vector) > threshold:
                union(i, j)

    groups: Dict[int, List[KBEntry]] = defaultdict(list)
    for i, e in enumerate(entries):
        groups[find(i)].append(e)

    clusters = [(threshold, g) for g in groups.values() if len(g) > 1]
    clusters.sort(key=lambda c: (-len(c[1]), c[1][0].entry_id))
    return clusters


def coverage_gaps(entries: Sequence[KBEntry], signatures: Sequence[str]) -> List[str]:
    covered = {signature_of(e.text) for e in entries}
    seen, gaps = set(), []
    for sig in signatures:
        if sig not in covered and sig not in seen: