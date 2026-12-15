```python
#!/usr/bin/env python3
"""Weekly retrospective agent.

Reads the last 7 days of task records, clusters them by (task_type, tool_sequence),
and emits up to 5 candidate KB entries as drafts containing:

    pattern_observed  - the cluster signature and what it looked like in practice
    frequency         - how many times the pattern occurred in the window
    suggested_rule    - a deterministic, promotable rule derived from the cluster

Drafts are appended to `knowledge/inbox.jsonl` and a review queue is opened in
`knowledge/queue.jsonl`. Approved drafts are promoted into `knowledge/base.jsonl`
by shelling out to `kb add`.

Usage:
    python weekly_retrospective.py run     [--days 7] [--limit 5] [--dry-run]
    python weekly_retrospective.py queue   [--show]
    python weekly_retrospective.py approve <draft_id> [...]
    python weekly_retrospective.py reject  <draft_id> [...]
    python weekly_retrospective.py promote [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent
KNOWLEDGE_DIR = Path(os.environ.get("KB_DIR", REPO_ROOT / "knowledge"))
INBOX_PATH = KNOWLEDGE_DIR / "inbox.jsonl"
QUEUE_PATH = KNOWLEDGE_DIR / "queue.jsonl"
BASE_PATH = KNOWLEDGE_DIR / "base.jsonl"

DEFAULT_RECORD_GLOBS = [
    "runs/*.jsonl",
    "tasks/*.jsonl",
    "logs/*.jsonl",
]

MAX_DRAFTS = 5
MIN_FREQUENCY = 2


# --------------------------------------------------------------------------- #
# record loading
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _record_paths(root: Path, globs: Iterable[str]) -> List[Path]:
    seen, out = set(), []
    for pattern in globs:
        for path in sorted(root.glob(pattern)):
            if path.is_file() and path not in seen and path not in (INBOX_PATH, QUEUE_PATH, BASE_PATH):
                seen.add(path)
                out.append(path)
    return out


def load_records(root: Path, globs: Iterable[str] = DEFAULT_RECORD_GLOBS) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    for path in _record_paths(root, globs):
        with path.open("r", encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    print(f"[warn] {path}:{lineno}: skipping malformed line", file=sys.stderr)
                    continue
                if isinstance(obj, dict):
                    obj.setdefault("_source", f"{path}:{lineno}")
                    records.append(obj)
    return records


def in_window(record: Dict[str, Any], cutoff: datetime) -> bool:
    ts = _parse_ts(record.get("ts") or record.get("timestamp") or record.get("created_at"))
    return bool(ts and ts >= cutoff)


# --------------------------------------------------------------------------- #
# clustering
# --------------------------------------------------------------------------- #
def tool_sequence(record: Dict[str, Any]) -> Tuple[str, ...]:
    raw = record.get("tool_sequence") or record.get("tools") or record.get("steps") or []
    seq: List[str] = []
    for step in raw:
        if isinstance(step, dict):
            name = step.get("tool") or step.get("name") or step.get("action") or "?"
        else:
            name = str(step)
        name = name.strip()
        if name and (not seq or seq[-1] != name):
            seq.append(name)
    return tuple(seq)


def cluster_key(record: Dict[str, Any]) -> Optional[Tuple[str, Tuple[str, ...]]]:
    task_type = str(record.get("task_type") or record.get("type") or "unknown").strip() or "unknown"
    return (task_type, tool_sequence(record))


def _success(record: Dict[str, Any]) -> Optional[bool]:
    for field in ("ok", "success", "status"):
        value = record.get(field)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            if value.lower() in {"ok", "success", "pass", "done", "true"}:
                return True
            if value.lower() in {"fail", "failed", "error", "false"}:
                return False
    return None


def build_clusters(records: List[Dict[str, Any]]) -> Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]]:
    buckets: Dict[Tuple[str, Tuple[str, ...]], List[Dict[str, Any]]] = defaultdict(list)
    for record in records:
        key = cluster_key(record)
        if key:
            buckets[key].append(record)

    clusters: Dict[Tuple[str, Tuple[str, ...]], Dict[str, Any]] = {}
    for key, items in buckets.items():
        outcomes = [o for o in (_success(r) for r in items) if o is not None]
        durations = [r.get("duration_ms") for r in items if isinstance(r.get("duration_ms"), (int, float))]
        clusters[key] = {
            "task_type": key[0],
            "tool_sequence": list(key[1]),
            "frequency": len(items),
            "success_rate": round(sum(outcomes) / len(outcomes), 3) if outcomes else None,
            "avg_duration_ms": round(sum(durations) / len(durations)) if durations else None,
            "sources": [r.get("_source") for r in items[:5] if r.get("_source")],
        }
    return clusters


# --------------------------------------------------------------------------- #
# draft generation
# --------------------------------------------------------------------------- #
def suggest_rule