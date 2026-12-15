```python
#!/usr/bin/env python3
"""
kb_seed.py — knowledge-base bootstrapper.

Reads the last N days (default 30) of *successful* task traces, extracts a
reusable pattern per task_type, deduplicates by task_type hash, and appends
structured entries to `knowledge/entries.jsonl`.

Entry schema:
    {
      "id":               str,   # sha1(task_type)[:16]
      "task_type":        str,
      "pattern":          dict,  # {sequence, input_schema, duration_ms_p50,
                                 #  token_cost_p50, retry_policy, fallback}
      "confidence":       float, # 0.0..1.0
      "source_trace_ids": [str],
      "created_at":       str    # ISO-8601 UTC
    }

CLI:
    sysctl kb seed --days 30 --dry-run
    sysctl kb seed --days 30
    sysctl kb seed --install-cron
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

TRACE_DB = Path(os.environ.get("TRACE_DB", "traces.sqlite"))
KB_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
KB_ENTRIES = KB_DIR / "entries.jsonl"
CRON_MARKER = "sysctl kb seed"
CRON_SCHEDULE = "17 3 * * *"  # nightly, 03:17 local


# --------------------------------------------------------------------------- #
# trace model
# --------------------------------------------------------------------------- #
@dataclass
class Trace:
    trace_id: str
    task_type: str
    status: str
    started_at: datetime
    duration_ms: int
    token_cost: int
    sequence: list[str] = field(default_factory=list)
    input_schema: dict = field(default_factory=dict)
    retries: int = 0
    fallback: str | None = None


@dataclass
class SeedResult:
    scanned: int = 0
    succeeded: int = 0
    written: int = 0
    updated: int = 0
    skipped: int = 0
    entries: list[dict] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# reading traces
# --------------------------------------------------------------------------- #
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def read_traces(days: int, db: Path = TRACE_DB) -> Iterator[Trace]:
    """Yield traces from the last `days` days, newest first."""
    cutoff = utcnow() - timedelta(days=days)
    if not db.exists():
        return
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    q = (
        "SELECT trace_id, task_type, status, started_at, duration_ms, "
        "token_cost, sequence, input_schema, retries, fallback "
        "FROM traces WHERE started_at >= ? ORDER BY started_at DESC"
    )
    for row in con.execute(q, (cutoff.isoformat(),)):
        yield Trace(
            trace_id=row["trace_id"],
            task_type=row["task_type"],
            status=row["status"],
            started_at=datetime.fromisoformat(row["started_at"]),
            duration_ms=int(row["duration_ms"] or 0),
            token_cost=int(row["token_cost"] or 0),
            sequence=json.loads(row["sequence"] or "[]"),
            input_schema=json.loads(row["input_schema"] or "{}"),
            retries=int(row["retries"] or 0),
            fallback=row["fallback"],
        )
    con.close()


# --------------------------------------------------------------------------- #
# pattern extraction
# --------------------------------------------------------------------------- #
def task_type_hash(task_type: str) -> str:
    return hashlib.sha1(task_type.strip().lower().encode()).hexdigest()[:16]


def confidence(n: int, retry_rate: float) -> float:
    """More traces => higher confidence; retries/fallbacks erode it."""
    base = min(0.95, 0.40 + 0.05 * n)
    return round(max(0.05, base * (1.0 - 0.5 * retry_rate)), 3)


def build_pattern(traces: list[Trace]) -> dict:
    seqs = [t.sequence for t in traces if t.sequence]
    modal = max(set(map(tuple, seqs)), key=seqs.count) if seqs else []
    retries = [t.retries for t in traces]
    fallbacks = [t.fallback for t in traces if t.fallback]
    return {
        "sequence": list(modal),
        "input_schema": traces[0].input_schema if traces else {},
        "duration_ms_p50": int(statistics.median([t.duration_ms for t in traces]))
        if traces
        else 0,
        "token_cost_p50": int(statistics.median([t.token_cost for t in traces]))
        if traces
        else 0,
        "retry_rate": round(sum(1 for r in retries if r) / len(traces), 3)
        if traces
        else 0.0,
        "fallback": statistics.mode(fallbacks) if fallbacks else None,
        "sample_count": len(traces),
    }


def group_by_task_type(traces: Iterable[Trace]) -> dict[str, list[Trace]]:
    out: dict[str, list[Trace]] = {}
    for t in traces:
        if t.status != "success":
            continue
        out.setdefault(t.task_type.strip(), []).append(t)
    return out


# --------------------------------------------------------------------------- #
# KB write (dedupe by task_type hash)
# --------------------------------------------------------------------------- #
def load_existing(path: Path = KB_ENTRIES) -> dict[str, dict]:
    if not path.exists():
        return {}
    index: dict[str, dict] = {}
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            index[e["id"]] = e
    return index


def seed(days: int = 30, dry_run: bool = False) -> SeedResult:
    res = SeedResult()
    existing = load_existing()

    for task_type, traces in group_by_task_type(read_traces(days)).items():
        res.scanned += len(traces)
        res.succeeded += 1
        tid = task_type_hash(task_type)
        pattern = build_pattern(traces)
        entry = {
            "id": tid,
            "task_type": task_type,
            "pattern": pattern,
            "confidence": confidence(len(traces), pattern["retry_rate"]),
            "source_trace_ids": [t.trace_id for t in traces],
            "created_at": utcnow().isoformat(timespec="seconds"),
        }
        if tid in existing:
            entry["created_at"] = existing[tid]["created_at"]
            res.updated += 1
        else:
            res.written += 1
        res.entries.append(entry)

    if not dry_run and res.entries:
        KB_DIR.mkdir(parents=True, exist_ok=True)
        with KB_ENTRIES.open("w") as fh:
            for e in sorted(res.entries, key=lambda x: x["task_type"]):
                fh.write(json.dumps(e, sort_keys=True) + "\n")

    return res


# --------------------------------------------------------------------------- #
# cron registration
# --------------------------------------------------------------------------- #
def install_cron() -> str:
    line = f"{CRON_SCHEDULE} cd {Path.cwd()} && {sys.executable} {__file__} --days 30 >> logs/kb_seed.log 2>&1 # {CRON_MARKER}\n"
    cur = ""
    crontab = Path(os.environ.get("CRONTAB", "/tmp/crontab"))
    if crontab.exists():
        cur = crontab.read_text()
   