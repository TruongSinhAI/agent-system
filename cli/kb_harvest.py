"""kb — knowledge-base CLI: harvest candidate patterns from the task log store.

Adds two commands and wires them into the scheduler:

* ``kb harvest``  — scan the task log store, group traces by
  ``trigger_signature``, print a candidate-pattern table (count, avg
  duration) and write accepted entries to the knowledge base.
  Flags: ``--since`` (default ``24h``), ``--min-cluster`` (default ``3``),
  ``--dry-run``, ``--export <path>``.
* ``kb stats``    — entry count, entries added/removed in the last 7d,
  top 10 most-reused patterns.

Both are registered as a nightly job at 02:00.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

import click

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DEFAULT_SINCE = "24h"
DEFAULT_MIN_CLUSTER = 3
NIGHTLY_HOUR = 2
NIGHTLY_MINUTE = 0
STATS_WINDOW = timedelta(days=7)

KB_PATH = Path(os.environ.get("KB_PATH", ".kb/knowledge.sqlite"))
LOG_PATH = Path(os.environ.get("KB_LOG_PATH", ".kb/tasklog.sqlite"))

_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(ms|s|m|h|d)$", re.IGNORECASE)
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_duration(text: str) -> timedelta:
    """Parse a human duration such as ``24h``, ``30m``, ``500ms`` or ``7d``."""
    match = _DURATION_RE.match(text.strip())
    if not match:
        raise click.BadParameter(f"invalid duration {text!r} (use e.g. 24h, 30m, 7d)")
    value, unit = float(match.group(1)), match.group(2).lower()
    return timedelta(seconds=value * _UNIT_SECONDS[unit])


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def init_log_store(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS traces (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            trigger_signature TEXT NOT NULL,
            duration_ms       REAL NOT NULL,
            recorded_at       TEXT NOT NULL,
            payload           TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_traces_sig_time
            ON traces (trigger_signature, recorded_at);
        """
    )


def init_kb(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS entries (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            signature    TEXT NOT NULL UNIQUE,
            pattern      TEXT NOT NULL,
            hits         INTEGER NOT NULL DEFAULT 0,
            added_at     TEXT NOT NULL,
            removed_at   TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_entries_added ON entries (added_at);
        """
    )


# --------------------------------------------------------------------------
# harvest
# --------------------------------------------------------------------------


@dataclass
class Candidate:
    signature: str
    count: int
    avg_duration_ms: float
    accepted: bool = False
    payload: str | None = None


@dataclass
class HarvestReport:
    since: datetime
    min_cluster: int
    dry_run: bool
    candidates: list[Candidate] = field(default_factory=list)
    written: int = 0
    export_path: Path | None = None


def iter_traces(
    conn: sqlite3.Connection, since: datetime
) -> Iterator[sqlite3.Row]:
    cur = conn.execute(
        "SELECT trigger_signature, duration_ms, recorded_at, payload "
        "FROM traces WHERE recorded_at >= ? ORDER BY recorded_at",
        (since.isoformat(),),
    )
    yield from cur


def group_by_signature(rows: Iterable[sqlite3.Row]) -> list[Candidate]:
    buckets: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        buckets[row["trigger_signature"]].append(row)

    candidates: list[Candidate] = []
    for signature, group in buckets.items():
        durations = [r["duration_ms"] for r in group]
        candidates.append(
            Candidate(
                signature=signature,
                count=len(group),
                avg_duration_ms=sum(durations) / len(durations),
                payload=group[-1]["payload"],
            )
        )
    candidates.sort(key=lambda c: (-c.count, c.signature))
    return candidates


def harvest(
    since: timedelta = parse_duration(DEFAULT_SINCE),
    min_cluster: int = DEFAULT_MIN_CLUSTER,
    dry_run: bool = False,
    export: Path | None = None,
    log_path: Path = LOG_PATH,
    kb_path: Path = KB_PATH,
) -> HarvestReport:
    since_at = datetime.now(timezone.utc) - since
    report = HarvestReport(since=since_at, min_cluster=min_cluster, dry_run=dry_run)

    with _connect(log_path) as log_conn:
        init_log_store(log_conn)
        candidates = group_by_signature(iter_traces(log_conn, since_at))

    for cand in candidates:
        cand.accepted = cand.count >= min_cluster
        if cand.accepted:
            report.written += 0 if dry_run else 1

    if not dry_run:
        with _connect(kb_path) as kb_conn:
            init_kb(kb_conn)
            now = datetime.now(timezone.utc).isoformat()
            for cand in candidates:
                if not cand.accepted:
                    continue
                kb_conn.execute(
                    """
                    INSERT INTO entries (signature, pattern, hits, added_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(signature) DO UPDATE SET
                        hits = hits + excluded.hits,
                        removed_at = NULL
                    """,
                    (cand.signature, cand.payload or cand.signature, cand.count, now),
                )
            kb_conn.commit()

    if export is not None:
        export.parent.mkdir(parents=True, exist_ok=True)
        with export.open("w", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                ["signature", "count", "avg_duration_ms", "accepted", "payload"]
            )
            for cand in candidates:
                writer.writerow(
                    [
                        cand.signature,
                        cand.count,
                        f"{cand.avg_duration_ms:.3f}",
                        int(cand.accepted),
                        cand.payload or "",
                    ]
                )
        report.export_path = export

    report.candidates = candidates
    return report


def render_table(candidates: Sequence[Candidate]) -> str:
    if not candidates:
        return "no traces matched the --since window"
    header = f"{'SIGNATURE':<40} {'COUNT':>7} {'AVG_MS':>12}  ACCEPTED"
    lines = [header, "-" * len(header)]
    for cand in candidates:
        lines.append(
            f"{cand.signature:<40} {cand.count:>7} "
            f"{cand.avg_duration_ms:>12.1f}  {'yes' if cand.accepted else 'no'}"
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# stats
# --------------------------------------------------------------------------


@dataclass
class Stats:
    entry_count: int
    added_last_7d: int
    removed_last_7d: int
    top_patterns: list[tuple[str, int]]


def stats(kb_path: Path = KB_PATH, window: timedelta = STATS_WINDOW) -> Stats:
    with _connect(kb_path) as conn:
        init_kb(conn)
        cutoff = (datetime.now(timezone.utc) - window).isoformat()
        entry_count = conn.execute("SELECT COUNT(*) FROM