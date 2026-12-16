#!/usr/bin/env python3
"""Nightly promotion job: distil recurring episodes into `knowledge/patterns.md`.

Clusters `knowledge/episodes/*.jsonl` by (task_type, prompt_hash, tools_used).
Any cluster with >= 5 occurrences and zero failures is promoted to a distilled
entry of the form:

    ## <task_type> — <n> successful runs, p95 <ms>ms, avg <tokens> tokens
    <canonical tool sequence>
    <winning prompt template>

Entries older than 30 days with no recurrence are moved to
`knowledge/archive/patterns.md`.  Pass `--dry-run` to preview; a diff summary
is always emitted to stdout.
"""

from __future__ import annotations

import argparse
import difflib
import glob
import json
import os
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

EPISODE_GLOB = "knowledge/episodes/*.jsonl"
PATTERNS_PATH = "knowledge/patterns.md"
ARCHIVE_PATH = "knowledge/archive/patterns.md"

MIN_OCCURRENCES = 5
ARCHIVE_AFTER_DAYS = 30
P95_QUANTILE = 0.95


# --------------------------------------------------------------------------- #
# Episode model
# --------------------------------------------------------------------------- #
@dataclass
class Episode:
    task_type: str
    prompt_hash: str
    tools_used: Tuple[str, ...]
    failed: bool
    duration_ms: float
    tokens: int
    prompt_template: str
    seen_at: datetime
    source: str


def parse_timestamp(raw: Optional[str]) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


def load_episodes(path: str) -> Iterable[Episode]:
    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warn: {path}:{lineno}: bad JSON ({exc})", file=sys.stderr)
                continue
            tools = rec.get("tools_used") or rec.get("tools") or []
            yield Episode(
                task_type=str(rec.get("task_type", "unknown")),
                prompt_hash=str(rec.get("prompt_hash", "")),
                tools_used=tuple(str(t) for t in tools),
                failed=bool(rec.get("failed", rec.get("error", False))),
                duration_ms=float(rec.get("duration_ms", 0) or 0),
                tokens=int(rec.get("tokens", 0) or 0),
                prompt_template=str(rec.get("prompt_template", "")),
                seen_at=parse_timestamp(rec.get("timestamp") or rec.get("seen_at")),
                source=path,
            )


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #
ClusterKey = Tuple[str, str, Tuple[str, ...]]


@dataclass
class Cluster:
    key: ClusterKey
    episodes: List[Episode] = field(default_factory=list)

    @property
    def task_type(self) -> str:
        return self.key[0]

    @property
    def occurrences(self) -> int:
        return len(self.episodes)

    @property
    def failures(self) -> int:
        return sum(1 for e in self.episodes if e.failed)

    @property
    def last_seen(self) -> datetime:
        return max(e.seen_at for e in self.episodes)

    def canonical_tools(self) -> Tuple[str, ...]:
        """Most frequent tool sequence in the cluster; ties broken by length."""
        counts = Counter(e.tools_used for e in self.episodes)
        return max(counts.items(), key=lambda kv: (kv[1], len(kv[0])))[0]

    def winning_template(self) -> str:
        """Template from the most recent successful episode."""
        successful = sorted(
            (e for e in self.episodes if not e.failed),
            key=lambda e: e.seen_at,
            reverse=True,
        )
        return successful[0].prompt_template if successful else ""

    def p95_ms(self) -> float:
        durations = sorted(e.duration_ms for e in self.episodes if not e.failed)
        if not durations:
            return 0.0
        if len(durations) == 1:
            return durations[0]
        idx = P95_QUANTILE * (len(durations) - 1)
        low = int(idx)
        high = min(low + 1, len(durations) - 1)
        frac = idx - low
        return durations[low] * (1 - frac) + durations[high] * frac

    def avg_tokens(self) -> float:
        toks = [e.tokens for e in self.episodes if not e.failed]
        return statistics.fmean(toks) if toks else 0.0


def cluster(episodes: Iterable[Episode]) -> Dict[ClusterKey, Cluster]:
    buckets: Dict[ClusterKey, Cluster] = defaultdict(lambda: Cluster(key=("", "", ())))
    for ep in episodes:
        key = (ep.task_type, ep.prompt_hash, ep.tools_used)
        cluster_obj = buckets.get(key)
        if cluster_obj is None:
            cluster_obj = Cluster(key=key)
            buckets[key] = cluster_obj
        cluster_obj.episodes.append(ep)
    return buckets


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def render_entry(cluster: Cluster) -> str:
    task_type = cluster.task_type
    n = sum(1 for e in cluster.episodes if not e.failed)
    tools = " -> ".join(cluster.canonical_tools()) or "(no tools)"
    template = cluster.winning_template()
    lines = [
        f"## {task_type} — {n} successful runs, "
        f"p95 {cluster.p95_ms():.0f}ms, avg {cluster.avg_tokens():.0f} tokens",
        tools,
        template,
        "",
    ]
    return "\n".join(lines)


def render_document(entries: Sequence[str]) -> str:
    if not entries:
        return ""
    header = "# Promoted Patterns\n\n"
    return header + "\n".join(entries)


# --------------------------------------------------------------------------- #
# Archive handling
# --------------------------------------------------------------------------- #
def split_stale(
    existing: str,
    fresh_keys: set,
    now: datetime,
    cutoff: timedelta,
) -> Tuple[str, List[str]]:
    """Return (remaining_text, archived_entries) from the current patterns file."""
    if not existing:
        return "", []
    blocks = [b for b in existing.split("\n## ") if b.strip()]
    keep: List[str] = []
    archived: List[str] = []
    for block in blocks:
        body = block if block.startswith("# ") else "## " + block
        heading = next(
            (ln for ln in body.splitlines() if ln.startswith("## ")), ""
        )
        stamp = _extract_stamp(body)
        stale = stamp is not None and (now - stamp) > cutoff
        if heading in fresh_keys:
            keep.append(body.rstrip("\n"))
        elif stale:
            archived.append(body.rstrip("\n"))
        else:
            keep.append(body.rstrip("\n