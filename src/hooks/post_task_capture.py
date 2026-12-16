```python
#!/usr/bin/env python3
"""kb — knowledge-base capture hook for task completion.

Fires automatically on every task completion (success AND failure) and is also
exposed as a CLI:

    kb capture --task-id <id> --outcome success
    kb list --tag <tag> --limit 20

Both accept --dry-run, which prints the entry that would be written without
touching the store.

Store: knowledge/entries.jsonl  (one JSON object per line, append-only except
for the dedupe path which rewrites the matched line in place).

Entry schema:
    {
      "id":              str,   # stable content hash, used for dedupe rewrites
      "trigger_pattern": str,   # normalized trigger that produced the task
      "task_type":       str,   # e.g. "build", "test", "deploy", "refactor"
      "tag":             str,   # primary tag for `kb list --tag`
      "outcome":         str,   # "success" | "failure"
      "summary":         str,
      "duration_ms":     int,
      "hits":            int,   # times this entry has been re-observed
      "durations_ms":    [int], # every observed duration, oldest first
      "created_at":      str,   # ISO-8601, first observation
      "updated_at":      str    # ISO-8601, most recent observation
    }
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

STORE_PATH = Path(os.environ.get("KB_STORE", "knowledge/entries.jsonl"))
MAX_DURATIONS = 50


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _normalize(text: str) -> str:
    """Lowercase, collapse whitespace, strip punctuation noise."""
    text = re.sub(r"\s+", " ", (text or "").strip().lower())
    return re.sub(r"[^\w \-/]", "", text)


def _entry_id(trigger_pattern: str, task_type: str) -> str:
    return hashlib.sha1(f"{trigger_pattern}|{task_type}".encode()).hexdigest()[:16]


def _load(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                print(f"kb: skipping malformed line {lineno}: {exc}", file=sys.stderr)
    return entries


def _dump(path: Path, entries: Iterable[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
    tmp.replace(path)


# --------------------------------------------------------------------------- #
# capture
# --------------------------------------------------------------------------- #
def build_entry(
    task_id: str,
    outcome: str,
    *,
    trigger_pattern: str = "",
    task_type: str = "task",
    tag: str = "",
    summary: str = "",
    duration_ms: int = 0,
) -> Dict[str, Any]:
    trigger = _normalize(trigger_pattern or task_id)
    task_type = (task_type or "task").strip().lower()
    tag = _normalize(tag or task_type)
    now = _now()
    return {
        "id": _entry_id(trigger, task_type),
        "trigger_pattern": trigger,
        "task_type": task_type,
        "tag": tag,
        "outcome": outcome,
        "summary": summary,
        "duration_ms": int(duration_ms),
        "hits": 1,
        "durations_ms": [int(duration_ms)],
        "created_at": now,
        "updated_at": now,
    }


def capture(
    task_id: str,
    outcome: str,
    *,
    trigger_pattern: str = "",
    task_type: str = "task",
    tag: str = "",
    summary: str = "",
    duration_ms: int = 0,
    store: Path = STORE_PATH,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Serialize a task record, dedupe on trigger_pattern + task_type.

    Returns a result dict carrying `knowledge_delta`:
      "created" | "incremented" | "noop"
    """
    if outcome not in ("success", "failure"):
        raise ValueError(f"outcome must be success|failure, got {outcome!r}")

    entry = build_entry(
        task_id,
        outcome,
        trigger_pattern=trigger_pattern,
        task_type=task_type,
        tag=tag,
        summary=summary,
        duration_ms=duration_ms,
    )

    entries = _load(store)
    key = (entry["trigger_pattern"], entry["task_type"])

    for existing in entries:
        if (existing.get("trigger_pattern"), existing.get("task_type")) == key:
            existing["hits"] = int(existing.get("hits", 1)) + 1
            durations = list(existing.get("durations_ms", []))
            durations.append(int(entry["duration_ms"]))
            existing["durations_ms"] = durations[-MAX_DURATIONS:]
            existing["duration_ms"] = int(entry["duration_ms"])
            existing["outcome"] = outcome
            existing["updated_at"] = entry["updated_at"]
            if dry_run:
                return {
                    "task_id": task_id,
                    "knowledge_delta": "incremented",
                    "entry": existing,
                    "dry_run": True,
                }
            _dump(store, entries)
            return {
                "task_id": task_id,
                "knowledge_delta": "incremented",
                "entry": existing,
                "dry_run": False,
            }

    if dry_run:
        return {
            "task_id": task_id,
            "knowledge_delta": "created",
            "entry": entry,
            "dry_run": True,
        }

    entries.append(entry)
    _dump(store, entries)
    return {
        "task_id": task_id,
        "knowledge_delta": "created",
        "entry": entry,
        "dry_run": False,
    }


# --------------------------------------------------------------------------- #
# list
# --------------------------------------------------------------------------- #
def list_entries(
    *,
    tag: Optional[str] = None,
    limit: int = 20,
    store: Path = STORE_PATH,
) -> List[Dict[str, Any]]:
    entries = _load(store)
    if tag:
        want = _normalize(tag)
        entries = [e for e in entries if _normalize(e.get("tag", "")) == want]
    entries.sort(key=lambda e: e.get("updated_at", ""), reverse=True)
    return entries[: max(0, limit)]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _cmd_capture(args: argparse.Namespace) -> int:
    result = capture(
        args.task_id,
        args.outcome,
        trigger_pattern=args.trigger or "",
        task_type=args.task_type,
        tag=args.tag or "",
        summary=args.summary or "",
        duration_ms=args.duration_ms,
        store=Path(args.store),
        dry_run=args.dry_run,
    )
    if args.dry_run:
        print(json.dumps(result["entry"], indent=2, sort_keys=True))
    else:
        print(
            f"kb: {result['knowledge_delta']} "
            f"(hits={result['entry']['hits']}) {result['entry']['id']}"
        )
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    rows = list_entries(tag=args.tag, limit=args.limit, store=Path(args.store))
    for row in rows:
        print(
            f"{row['id']}  hits={row.get('hits', 1):<4} "
            f"{row.get('tag', ''):<16