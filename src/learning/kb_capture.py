```python
"""
Automatic knowledge-capture pipeline (post-task hook).

After every successful task the hook serializes a record and appends it to
`knowledge/entries.jsonl`.  Records are deduplicated by `task_signature`;
a repeat of the same signature increments `seen_count` instead of writing a
new line.

Public API
----------
capture_success(task)                 -> record
capture_failure(task, error)          -> record
query(task_signature, k=5)            -> list[record]  (nearest by token overlap)

CLI
---
    python knowledge_capture.py --backfill      # seed from last 30 days of logs
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

STORE_PATH = Path(os.environ.get("KNOWLEDGE_STORE", "knowledge/entries.jsonl"))
LOG_DIR = Path(os.environ.get("TASK_LOG_DIR", "logs/tasks"))
BACKFILL_DAYS = 30
SUMMARY_CHARS = 500
STOPWORDS = frozenset(
    """a an and are as at be but by for from has have how i if in into is it
    its of on or so that the their then there these they this to was were what
    when where which who will with you your please can should do does using""".split()
)

# --------------------------------------------------------------------------
# Normalization / hashing helpers
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def normalize_prompt(prompt: str) -> str:
    """Lowercase, strip noise, collapse whitespace."""
    if not prompt:
        return ""
    text = prompt.lower()
    text = re.sub(r"\s+", " ", text).strip()
    return text


def tokenize(prompt: str) -> List[str]:
    """Content tokens of a normalized prompt (stopwords removed)."""
    return [t for t in _TOKEN_RE.findall(normalize_prompt(prompt)) if t not in STOPWORDS]


def tool_call_sequence(task: Any) -> List[str]:
    """Ordered list of tool names invoked by a task."""
    calls = getattr(task, "tool_calls", None) or task.get("tool_calls", []) if isinstance(task, dict) else []
    names: List[str] = []
    for call in calls:
        if isinstance(call, dict):
            names.append(str(call.get("tool") or call.get("name") or ""))
        else:
            names.append(str(call))
    return [n for n in names if n]


def task_signature(prompt: str, tools: Sequence[str]) -> str:
    """Stable hash of normalized prompt + tool-call sequence."""
    payload = normalize_prompt(prompt) + "\x1f" + "\x1f".join(tools)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def output_summary(output: Any) -> str:
    text = output if isinstance(output, str) else json.dumps(output, default=str)
    return text[:SUMMARY_CHARS]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------


@dataclass
class Record:
    task_signature: str
    task_type: str
    tools_used: List[str]
    params: Dict[str, Any]
    duration_ms: int
    tokens: int
    output_summary: str
    timestamp: str
    seen_count: int = 1
    status: str = "success"
    error: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(self.__dict__, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, line: str) -> "Record":
        return cls(**json.loads(line))


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------


class KnowledgeStore:
    """Append-only JSONL store with in-memory signature index."""

    def __init__(self, path: Path = STORE_PATH) -> None:
        self.path = Path(path)
        self._index: Dict[str, int] = {}  # signature -> line offset in file list
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = Record.from_json(line)
                except (TypeError, json.JSONDecodeError):
                    continue
                self._index[rec.task_signature] = i

    def _append(self, record: Record) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(record.to_json() + "\n")

    def _rewrite_line(self, offset: int, record: Record) -> None:
        lines = self.path.read_text(encoding="utf-8").splitlines()
        if 0 <= offset < len(lines):
            lines[offset] = record.to_json()
            self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # -- writes ------------------------------------------------------------

    def put(self, record: Record) -> Record:
        """Insert or deduplicate (increment `seen_count`)."""
        sig = record.task_signature
        if sig in self._index:
            existing = self.read(sig)
            if existing is not None:
                existing.seen_count += 1
                existing.timestamp = record.timestamp
                self._rewrite_line(self._index[sig], existing)
                return existing
        self._append(record)
        self._index[sig] = len(self._index)
        return record

    # -- reads -------------------------------------------------------------

    def read(self, signature: str) -> Optional[Record]:
        if not self.path.exists():
            return None
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = Record.from_json(line)
                except (TypeError, json.JSONDecodeError):
                    continue
                if rec.task_signature == signature:
                    return rec
        return None

    def all(self) -> List[Record]:
        if not self.path.exists():
            return []
        out: List[Record] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(Record.from_json(line))
                except (TypeError, json.JSONDecodeError):
                    continue
        return out


_DEFAULT_STORE = KnowledgeStore()


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def _build_record(task: Any, status: str, error: Optional[str]) -> Record:
    prompt = task.get("prompt", "") if isinstance(task, dict) else getattr(task, "prompt", "")
    tools = tool_call_sequence(task)
    params = task.get("params", {}) if isinstance(task, dict) else getattr(task, "params", {})
    return Record(
        task_signature=task_signature(prompt, tools),
        task_type=str(task.get("task_type", "unknown") if isinstance(task, dict)
                     else getattr(task, "task_type", "unknown")),
        tools_used=tools,
        params=params if isinstance(params, dict) else {"value": params},
        duration_ms=int(task.get("duration_ms", 0) if isinstance(task, dict)
                        else getattr(task, "duration_ms", 0)),
        tokens=int(task.get("tokens", 0) if isinstance(task, dict)
                   else getattr(task, "tokens", 0)),
        output_summary=output_summary(task.get("output", "") if isinstance(task, dict)
                                      else getattr(task, "output", "")),
        timestamp=now_iso(),
        status=status,
        error=error,
    )


def capture_success(task: Any, store: KnowledgeStore = _DEFAULT_STORE) -> Record:
    """Post-task hook: serialize and store a successful task record."""
    return store.put(_build_record(task, "success", None))


def capture_failure(task: Any, error: Any, store: KnowledgeStore = _DEFAULT_STORE) -> Record:
    """Post-task hook: store a failed task record (still deduplicated)."""
    return store.put(_build_record(task, "failure", str(error)))


def query(task_signature: str, k: int = 5, store: KnowledgeStore = _DEFAULT_STORE) -> List[Record]:
    """Return the `k` nearest records by token overlap on the normalized prompt.

    `