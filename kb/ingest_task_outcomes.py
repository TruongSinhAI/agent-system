#!/usr/bin/env python3
"""
nightly_kb_ingest.py — nightly knowledge-base ingestion job.

Reads the last 24h of task records (task_id, type, prompt, tool calls, final
output, duration, retry count), distills each into a compact pattern/solution
summary, and writes deduplicated entries to knowledge/entries/*.json using the
schema:

    {id, task_type, pattern, solution, tags[], source_task_id,
     created_at, hit_count, last_hit_at}

Deduplication is by embedding cosine similarity with threshold 0.88: on match
the existing entry's hit_count is incremented and last_hit_at refreshed instead
of inserting a new file.

Run with --seed-all to backfill the full historical task set (currently 747
tasks) so the KB is not empty at week's end.

Usage:
    python nightly_kb_ingest.py                # nightly window (last 24h)
    python nightly_kb_ingest.py --seed-all     # one-time full backfill
    python nightly_kb_ingest.py --dry-run      # no writes
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

LOOKBACK_HOURS = 24
SIMILARITY_THRESHOLD = 0.88
EMBEDDING_DIM = 384

REPO_ROOT = Path(__file__).resolve().parent
KB_DIR = REPO_ROOT / "knowledge" / "entries"
TASK_SOURCE = REPO_ROOT / "tasks" / "records.jsonl"
LOCK_FILE = REPO_ROOT / "knowledge" / ".ingest.lock"
LOG_FILE = REPO_ROOT / "logs" / "kb_ingest.log"

SEED_TASK_COUNT = 747  # expected historical volume for the initial backfill

# --------------------------------------------------------------------------
# Utilities
# --------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    line = f"[{iso(utcnow())}] {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# --------------------------------------------------------------------------
# Task records
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    task_id: str
    task_type: str
    prompt: str
    tool_calls: list[str] = field(default_factory=list)
    final_output: str = ""
    duration_s: float = 0.0
    retry_count: int = 0
    finished_at: datetime = field(default_factory=utcnow)

    @staticmethod
    def from_dict(raw: dict) -> "TaskRecord":
        finished = raw.get("finished_at") or raw.get("created_at")
        if isinstance(finished, str):
            try:
                finished_dt = datetime.fromisoformat(finished.replace("Z", "+00:00"))
            except ValueError:
                finished_dt = utcnow()
        else:
            finished_dt = utcnow()
        if finished_dt.tzinfo is None:
            finished_dt = finished_dt.replace(tzinfo=timezone.utc)
        return TaskRecord(
            task_id=str(raw["task_id"]),
            task_type=str(raw.get("type") or raw.get("task_type") or "unknown"),
            prompt=str(raw.get("prompt") or ""),
            tool_calls=[str(t) for t in (raw.get("tool_calls") or [])],
            final_output=str(raw.get("final_output") or raw.get("output") or ""),
            duration_s=float(raw.get("duration") or raw.get("duration_s") or 0.0),
            retry_count=int(raw.get("retry_count") or 0),
            finished_at=finished_dt,
        )


def iter_task_records(since: datetime) -> Iterator[TaskRecord]:
    """Stream task records finished at or after `since`."""
    if not TASK_SOURCE.exists():
        log(f"task source missing: {TASK_SOURCE}")
        return
    with TASK_SOURCE.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                log(f"skip malformed line {lineno} in {TASK_SOURCE.name}")
                continue
            try:
                rec = TaskRecord.from_dict(raw)
            except (KeyError, TypeError, ValueError):
                log(f"skip unparseable record at line {lineno}")
                continue
            if rec.finished_at >= since:
                yield rec


# --------------------------------------------------------------------------
# Distillation
# --------------------------------------------------------------------------

_STOPWORDS = set(
    """a an the and or but if then else for to of in on at by with from as is are was
    were be been being this that these those it its i you we they he she them my your
    our their please need want make do does did done can could should would will shall
    may might must not no yes about into over under again further once here there when
    where how all any both each few more most other some such only own same so than too
    very just also using use used""".split()
)

_TOKEN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_\-]{1,}")


def tokenize(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text) if t.lower() not in _STOPWORDS]


def distill(rec: TaskRecord) -> tuple[str, str, list[str]]:
    """Return (pattern, solution, tags) distilled from a raw task record."""
    prompt_tokens = tokenize(rec.prompt)
    output_tokens = tokenize(rec.final_output)

    # Pattern: the recurring shape of the request — leading intent plus the
    # dominant tool sequence.
    intent = " ".join(prompt_tokens[:12]) or rec.task_type
    tool_seq = " -> ".join(dict.fromkeys(rec.tool_calls)) or "no-tools"
    pattern = f"{rec.task_type}: {intent} [{tool_seq}]"

    # Solution: the terminal, non-empty portion of the output, collapsed.
    solution_src = rec.final_output.strip() or rec.prompt.strip()
    solution = re.sub(r"\s+", " ", solution_src).strip()
    if len(solution) > 600:
        solution = solution[:597].rstrip() + "..."

    tags = {rec.task_type.lower