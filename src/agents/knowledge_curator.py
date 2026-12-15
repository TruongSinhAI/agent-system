```python
"""Nightly knowledge curator agent.

Runs nightly (``python -m src.agents.knowledge_curator --run``) and performs
five steps against the knowledge base:

  1. clusters ``knowledge/base.jsonl`` by ``task_type``,
  2. flags entries with ``seen_count == 1`` and age > 7 days as ``unproven``
     and entries untouched for 30 days as ``stale``,
  3. merges clusters whose tag sets exceed 0.95 similarity into a single
     generalized entry carrying a broader ``tags`` list,
  4. writes ``reports/curator_report.md`` with counts of new / merged /
     unproven / stale entries plus the top 10 knowledge gaps from
     ``knowledge/gaps.jsonl``,
  5. appends a one-line summary to the daily ops log.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KNOWLEDGE_PATH = Path("knowledge/base.jsonl")
GAPS_PATH = Path("knowledge/gaps.jsonl")
REPORT_PATH = Path("reports/curator_report.md")
OPS_LOG_DIR = Path("logs")

UNPROVEN_AGE_DAYS = 7          # seen_count == 1 and older than this -> unproven
STALE_AGE_DAYS = 30            # untouched for this many days -> stale
MERGE_SIMILARITY = 0.95        # tag-set similarity above which clusters merge
TOP_GAPS = 10                  # knowledge gaps listed in the report


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [t.strip() for t in value.split(",") if t.strip()]
    if isinstance(value, Iterable):
        return [str(t).strip() for t in value if str(t).strip()]
    return []


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:  # pragma: no cover
                print(f"warning: {path}:{lineno}: {exc}", file=sys.stderr)
    return entries


def dump_jsonl(path: Path, entries: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, sort_keys=True, default=str) + "\n")


def jaccard(left: Iterable[str], right: Iterable[str]) -> float:
    a, b = set(left), set(right)
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)


# --------------------------------------------------------------------------- #
# Curation steps
# --------------------------------------------------------------------------- #

def cluster_by_task_type(entries: Sequence[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Step 1 -- group knowledge entries by their ``task_type``."""


# --------------------------------------------------------------------------- #
# Knowledge Curator (weekly)
# --------------------------------------------------------------------------- #
#
# Runs weekly (``python -m src.agents.knowledge_curator --weekly``) over
# ``knowledge/candidates.jsonl`` and performs three curation actions:
#
#   1. merges near-duplicate signatures (cosine similarity > 0.92) into a
#      single entry whose ``use_count`` is the sum of the merged counts,
#   2. demotes entries unused for 30 days to ``knowledge/archive.jsonl``,
#   3. promotes candidates with >= 3 observed successes and no near-misses
#      into ``knowledge/base.jsonl``.
#
# A human-readable diff is written to ``reports/kb_weekly.md`` and a single
# changelog line is appended to ``knowledge/CHANGELOG.md``.

CANDIDATES_PATH = Path("knowledge/candidates.jsonl")
ARCHIVE_PATH = Path("knowledge/archive.jsonl")
WEEKLY_REPORT_PATH = Path("reports/kb_weekly.md")
CHANGELOG_PATH = Path("knowledge/CHANGELOG.md")

DUPLICATE_SIMILARITY = 0.92    # cosine similarity above which signatures merge
DEMOTE_IDLE_DAYS = 30          # unused for this many days -> archive
PROMOTE_SUCCESSES = 3          # observed successes required for promotion


def _signature(entry: dict[str, Any]) -> list[str]:
    """Tokenise an entry signature into a bag-of-words vector."""
    tokens: list[str] = []
    tokens.extend(_as_tags(entry.get("signature")))
    tokens.extend(_as_tags(entry.get("tags")))
    text = str(entry.get("signature_text") or entry.get("text") or "")
    tokens.extend(t for t in text.lower().split() if len(t) > 2)
    return tokens


def cosine_similarity(left: Iterable[str], right: Iterable[str]) -> float:
    """Cosine similarity over term-frequency vectors."""
    left_counts, right_counts = Counter(left), Counter(right)
    if not left_counts or not right_counts:
        return 0.0
    shared = set(left_counts) & set(right_counts)
    dot = sum(left_counts[t] * right_counts[t] for t in shared)
    if not dot:
        return 0.0
    norm_left = sum(v * v for v in left_counts.values()) ** 0.5
    norm_right = sum(v * v for v in right_counts.values()) ** 0.5
    return dot / (norm_left * norm_right)


def _merge_pair(kept: dict[str, Any], absorbed: dict[str, Any]) -> dict[str, Any]:
    """Fold ``absorbed`` into ``kept`` summing use counts."""
    merged = dict(kept)
    merged["use_count"] = _as_int(kept.get("use_count")) + _as_int(absorbed.get("use_count"))
    merged["success_count"] = (
        _as_int(kept.get("success_count")) + _as_int(absorbed.get("success_count"))
    )
    merged["near_misses"] = _as_int(kept.get("near_misses")) + _as_int(absorbed.get("near_misses"))
    merged["tags"] = sorted(set(_as_tags(kept.get("tags"))) | set(_as_tags(absorbed.get("tags"))))
    merged["merged_from"] = sorted(
        set(kept.get("merged_from", [])) | {absorbed.get("id")} - {None}
    )
    merged["updated_at"] = _utcnow().