#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with four verbs:

  kb search <query> [--limit 5] [--tag T] [--kind K] [--no-embed] [--json]
                                        BM25 over entry text, optionally
                                        blended with an embedding score
                                        (reciprocal-rank fusion); returns the
                                        top N with signature, reuse_count and
                                        last_used.
  kb stats [--json]                     entries, top-20 signatures by reuse,
                                        average duration by category and
                                        stale entries (>30d untouched).
  kb promote <id> [--json]              manually mark an entry as
                                        canonical/preferred so retrieval and
                                        the daily summary prefer it.
  kb prune [--stale-days 30] [--min-reuse 1] [--dry-run] [--json]
                                        archive low-reuse entries to
                                        ``knowledge/archive.jsonl`` and drop
                                        them from the live index.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Archived entries are appended, one JSON object per
line, to ``data/knowledge/archive.jsonl``.

``kb stats`` is also the single source of truth for the reuse curve: the daily
summary imports :func:`stats_payload` / :func:`daily_summary_lines` so the
operator sees reuse, not just task count.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_INDEX_PATH = Path("data/knowledge/index.json")
DEFAULT_ARCHIVE_PATH = Path("data/knowledge/archive.jsonl")
DEFAULT_STALE_DAYS = 30
DEFAULT_SEARCH_LIMIT = 5
DEFAULT_TOP_SIGNATURES = 20
DEFAULT_MIN_REUSE = 1

BM25_K1 = 1.5
BM25_B = 0.75
RRF_K = 60

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_days(value: str) -> int:
    try:
        return max(0, int(value))
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}")


def _index_path() -> Path:
    import os

    return Path(os.environ.get("KB_INDEX_PATH", DEFAULT_INDEX_PATH))


def _archive_path() -> Path:
    import os

    return Path(os.environ.get("KB_ARCHIVE_PATH", DEFAULT_ARCHIVE_PATH))


def _load_index(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    path = path or _index_path()
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []


def _save_index(entries: List[Dict[str, Any]], path: Optional[Path] = None) -> None:
    path = path or _index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2, sort_keys=True), encoding="utf-8")


def _age_days(entry: Dict[str, Any]) -> float:
    raw = entry.get("last_used_at") or entry.get("created_at")
    if not raw:
        return float("inf")
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return float("inf")
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (_now() - ts).total_seconds() / 86400.0


def _signature(entry: Dict[str, Any]) -> str:
    sig = entry.get("signature")
    if sig:
        return str(sig)
    parts = [str(entry.get("task_type") or entry.get("category") or "unknown")]
    parts.extend(str(t) for t in entry.get("tags", [])[:3])
    return ":".join(parts)


def _tokenize(text: str) -> List[str]:
    return _TOKEN_RE.findall(text.lower())


def _entry_text(entry: Dict[str, Any]) -> str:
    chunks = [
        str(entry.get("title") or ""),
        str(entry.get("body") or ""),
        str(entry.get("signature") or ""),
        " ".join(str(t) for t in entry.get("tags", [])),
        str(entry.get("task_type") or ""),
    ]
    return " ".join(chunks)


def _bm25(
    query_terms: Sequence[str], docs: Sequence[List[str]]
) -> List[float]:
    if not docs or not query_terms:
        return [0.0] * len(docs)
    lengths = [len(d) or 1 for d in docs]
    avgdl = sum(lengths) / len(lengths)
    tf: List[Counter] = [Counter(d) for d in docs]
    df: Counter = Counter()
    for term in query_terms:
        if any(term in d for d in docs):
            df[term] += 1
    n = len(docs)
    scores = [0.0] * n
    for term in query_terms:
        if term not in df:
            continue
        idf = math.log(1.0 + (n - df[term] + 0.5) / (df[term] + 0.5))
        for i in range(n):
            f = tf[i][term]
            if not f:
                continue
            denom = f + BM25_K1 * (1.0 - BM2