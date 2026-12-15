```python
#!/usr/bin/env python3
"""Daily retrospective CLI.

    retro --date today --write-kb

Pipeline:
  1. pull every task record (1053 rows) from the task store
  2. tag each record with a task_type from config/task_taxonomy.yaml
  3. compute count / success_rate / p50 / p95 duration per task_type
  4. extract the top-3 most repeated tool-call sequences and argument patterns
  5. distil 3-10 entries into the knowledge base using the schema
     {key, task_type, pattern, evidence_count, first_seen, last_seen}

Idempotent: re-running the same day updates evidence_count / last_seen on an
existing key instead of appending a duplicate entry.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

TOTAL_TASK_RECORDS = 1053
MAX_KB_ENTRIES = 10
MIN_KB_ENTRIES = 3
TOP_N_PATTERNS = 3
TAXONOMY_PATH = Path("config/task_taxonomy.yaml")
KB_PATH = Path("kb/retro_entries.jsonl")

# --------------------------------------------------------------------------
# tiny YAML subset loader (no third-party dependency required)
# --------------------------------------------------------------------------


def _coerce_scalar(raw: str) -> Any:
    raw = raw.strip()
    if not raw:
        return ""
    if raw.startswith(("'", '"')) and raw.endswith(raw[0]) and len(raw) >= 2:
        return raw[1:-1]
    low = raw.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "none", "~"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def load_taxonomy(path: Path) -> Dict[str, Any]:
    """Parse the keyword taxonomy.

    Expected shape::

        version: 1
        types:
          - name: debugging
            keywords: [traceback, exception, stack, fix, regress]
            weight: 3
          - name: refactor
            keywords: [rename, extract, split, simplify]
    """
    if not path.exists():
        raise SystemExit(f"taxonomy not found: {path}")

    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Any]] = [(-1, root)]
    current_list: Optional[List[Dict[str, Any]]] = None

    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
            current_list = None

        parent = stack[-1][1]

        if stripped.startswith("- "):
            item: Dict[str, Any] = {}
            if not isinstance(parent, list):
                raise SystemExit(f"malformed taxonomy at: {line!r}")
            parent.append(item)
            current_list = parent
            rest = stripped[2:].strip()
            if rest:
                k, _, v = rest.partition(":")
                item[k.strip()] = _coerce_scalar(v)
            continue

        if stripped.endswith(":") and ":" not in stripped[:-1]:
            key = stripped[:-1].strip()
            child: List[Any] = []
            if isinstance(parent, dict):
                parent[key] = child
            stack.append((indent, child))
            current_list = child
            continue

        k, _, v = stripped.partition(":")
        if isinstance(parent, dict):
            parent[k.strip()] = _coerce_scalar(v)

    types = root.get("types") or []
    taxonomy: List[Dict[str, Any]] = []
    for entry in types:
        name = str(entry.get("name", "")).strip()
        if not name:
            continue
        keywords = [str(k).lower() for k in (entry.get("keywords") or [])]
        taxonomy.append(
            {
                "name": name,
                "keywords": keywords,
                "weight": float(entry.get("weight", 1.0)),
            }
        )
    if not taxonomy:
        raise SystemExit("taxonomy defines no task types")
    return {"version": root.get("version", 1), "types": taxonomy}


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    started_at: datetime
    finished_at: Optional[datetime]
    status: str
    title: str
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def duration_s(self) -> Optional[float]:
        if self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def succeeded(self) -> bool:
        return self.status.lower() in ("success", "succeeded", "done", "ok")

    @property
    def haystack(self) -> str:
        return f"{self.title} {' '.join(c.get('tool', '') for c in self.tool_calls)}".lower()


class TaskStore:
    """Read-only access to the task table."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def fetch_all(self) -> List[TaskRecord]:
        if not self.db_path.exists():
            raise SystemExit(f"task store not found: {self.db_path}")
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                "SELECT task_id, started_at, finished_at, status, title, tool_calls "
                "FROM tasks ORDER BY started_at"
            ).fetchall()
        finally:
            con.close()

        records: List[TaskRecord] = []
        for row in rows:
            try:
                calls = json.loads(row["tool_calls"] or "[]")
            except json.JSONDecodeError:
                calls = []
            records.append(
                TaskRecord(
                    task_id=row["task_id"],
                    started_at=_parse_ts(row["started_at"]),
                    finished_at=_parse_ts(row["finished_at"]),
                    status=row["status"] or "",
                    title=row["title"] or "",
                    tool_calls=calls if isinstance(calls, list) else [],
                )
            )
        return records


def _parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------------------
# step 2 — tagging
# --------------------------------------------------------------------------


def tag_record(record: TaskRecord, taxonomy: List[Dict[str, Any]]) -> str:
    scores: Dict[str, float] = {}
    for entry in taxonomy:
        hits = sum(1 for kw in entry["keywords"] if kw and kw in record.haystack)
        if hits:
            scores[entry["name"]] = hits * entry["weight"]
    if not scores:
        return "unclassified"
    return max(scores.items(), key=lambda kv: kv