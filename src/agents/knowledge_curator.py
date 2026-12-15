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
