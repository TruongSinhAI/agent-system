```python
"""
post_task_kb_hook.py
--------------------
Automatic post-task knowledge capture hook.

Runs after every successful task, extracts the run record, and persists a
structured entry to the knowledge base at ``data/kb/entries.jsonl``.

Entry schema (one JSON object per line):

    {
      "id":             str,   # uuid4 hex
      "created_at":     str,   # ISO-8601 UTC
      "task_type":      str,
      "prompt_hash":    str,   # sha256 of normalised input signature
      "strategy":       str,
      "outcome":        str,   # "success" | "failure"
      "artifacts":      list,  # paths / ids produced
      "tags":           list,
      "seen_count":     int,   # incremented on duplicate (prompt_hash, task_type)
      "input_signature": str,
      "tools_used":     list,
      "final_output_summary": str,
      "duration":       float, # seconds
      "token_cost":     int
    }

Deduplication key: (prompt_hash, task_type). A repeated similar task does NOT
create a new row; it increments ``seen_count`` on the existing row.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

KB_PATH = Path(os.environ.get("KB_ENTRIES_PATH", "data/kb/entries.jsonl"))
LOCK_PATH = KB_PATH.with_suffix(".lock")

_DEDUP_FIELDS = ("prompt_hash", "task_type")
_LOCK = threading.RLock()


# --------------------------------------------------------------------------- #
# Record model
# --------------------------------------------------------------------------- #
@dataclass
class KbEntry:
    id: str
    created_at: str
    task_type: str
    prompt_hash: str
    strategy: str
    outcome: str
    artifacts: List[str]
    tags: List[str]
    seen_count: int = 1
    input_signature: str = ""
    tools_used: List[str] = field(default_factory=list)
    final_output_summary: str = ""
    duration: float = 0.0
    token_cost: int = 0

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


# --------------------------------------------------------------------------- #
# Extraction helpers
# --------------------------------------------------------------------------- #
def _normalise(text: str) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip().lower())
    return re.sub(r"0x[0-9a-f]+|\b[0-9a-f]{8,}\b", "<hex>", text)


def prompt_hash(input_signature: str) -> str:
    return hashlib.sha256(_normalise(input_signature).encode("utf-8")).hexdigest()


def extract_run_record(
    task_type: str,
    input_signature: str,
    tools_used: Iterable[str],
    final_output_summary: str,
    duration: float,
    token_cost: int,
    *,
    strategy: str = "",
    outcome: str = "success",
    artifacts: Optional[Iterable[str]] = None,
    tags: Optional[Iterable[str]] = None,
) -> KbEntry:
    """Build a structured knowledge-base entry from a finished task run."""
    ph = prompt_hash(input_signature)
    return KbEntry(
        id=uuid.uuid4().hex,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        task_type=task_type or "unknown",
        prompt_hash=ph,
        strategy=strategy or task_type or "unknown",
        outcome=outcome,
        artifacts=list(artifacts or []),
        tags=sorted(set(list(tags or []) + [task_type or "unknown"])),
        seen_count=1,
        input_signature=_normalise(input_signature)[:2048],
        tools_used=sorted({str(t) for t in tools_used or []}),
        final_output_summary=(final_output_summary or "")[:4096],
        duration=float(duration),
        token_cost=int(token_cost),
    )


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
def _ensure_parent() -> None:
    KB_PATH.parent.mkdir(parents=True, exist_ok=True)


def _dedup_key(entry: KbEntry) -> tuple:
    return tuple(getattr(entry, f) for f in _DEDUP_FIELDS)


def _read_all() -> List[Dict[str, Any]]:
    if not KB_PATH.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with KB_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _write_all(rows: List[Dict[str, Any]]) -> None:
    _ensure_parent()
    tmp = KB_PATH.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, KB_PATH)


def capture(entry: KbEntry) -> Dict[str, Any]:
    """Write ``entry`` to the KB, or increment ``seen_count`` on a duplicate."""
    with _LOCK:
        _ensure_parent()
        rows = _read_all()
        index = {_dedup_key_from_row(r): i for i, r in enumerate(rows)}
        key = _dedup_key(entry)
        if key in index:
            row = rows[index[key]]
            row["seen_count"] = int(row.get("seen_count", 1)) + 1
            row["last_seen_at"] = entry.created_at
            row["outcome"] = entry.outcome
            row["duration"] = entry.duration
            row["token_cost"] = row.get("token_cost", 0) + entry.token_cost
            row["tools_used"] = sorted(set(row.get("tools_used", []) + entry.tools_used))
            row["tags"] = sorted(set(row.get("tags", []) + entry.tags))
            row["artifacts"] = sorted(set(row.get("artifacts", []) + entry.artifacts))
            _write_all(rows)
            return row
        rows.append(asdict(entry))
        _write_all(rows)
        return asdict(entry)


def _dedup_key_from_row(row: Dict[str, Any]) -> tuple:
    return tuple(row.get(f) for f in _DEDUP_FIELDS)


# --------------------------------------------------------------------------- #
# Hook
# --------------------------------------------------------------------------- #
def post_task_hook(task_type: str, **extra: Any) -> Callable:
    """Decorator: run ``fn`` and capture a KB entry on successful completion."""

    def decorator(fn: Callable) -> Callable:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            result = fn(*args, **kwargs)
            duration = time.perf_counter() - started
            if extra.get("outcome", "success") != "success":
                return result
            try:
                capture(
                    extract_run_record(
                        task_type=extra.get("task_type", task_type),
                        input_signature=extra.get("input_signature", repr((args, kwargs))),
                        tools_used=extra.get("tools_used", []),
                        final_output_summary=extra.get(
                            "final_output_summary", str(result)[:512]
                        ),
                        duration=duration,
                        token_cost=extra.get("token_cost", 0),
                        strategy=extra.get("strategy", task_type),
                        outcome="success",
                        artifacts=extra.get("artifacts", []),
                        tags=extra.get("tags", []),
                    )
                )
            except Exception:
                pass  # capture must never break the task
            return result

        return wrapper

    return decorator


def run_after_task