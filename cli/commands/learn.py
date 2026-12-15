```python
#!/usr/bin/env python3
"""`learn` CLI subcommand suite.

Subcommands
-----------
learn report                       Print knowledge-base growth, top-10 recurring
                                   task types, avg steps/duration per type, and
                                   the redundancy rate.
learn promote <entry_id>           Mark a record as canonical and bump its
                                   retrieval weight.
learn prune --older-than 30d --unused
                                   Archive records with zero retrievals in the
                                   window.
learn export --format md           Render the base into KNOWLEDGE.md for
                                   human review.

`learn report` is also wired into the daily cron so the operator receives a
one-line digest, e.g.:  'KB +42 entries, 3 new task types, 7 pruned'.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_DB = os.environ.get("LEARN_DB", ".learn/knowledge.db")
DEFAULT_EXPORT = os.environ.get("LEARN_EXPORT", "KNOWLEDGE.md")
PROMOTE_WEIGHT_BUMP = 0.25
TOP_N_TYPES = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id            TEXT PRIMARY KEY,
    task_type     TEXT NOT NULL,
    steps         INTEGER NOT NULL DEFAULT 0,
    duration_s    REAL    NOT NULL DEFAULT 0,
    retrievals    INTEGER NOT NULL DEFAULT 0,
    weight        REAL    NOT NULL DEFAULT 1.0,
    canonical     INTEGER NOT NULL DEFAULT 0,
    archived      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL,
    last_used_at  TEXT,
    summary       TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_records_task_type ON records(task_type);
CREATE INDEX IF NOT EXISTS idx_records_created   ON records(created_at);
"""


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #
def connect(path: str = DEFAULT_DB) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def parse_window(spec: str) -> timedelta:
    """Parse '30d', '12h', '45m', '7' (days)."""
    spec = spec.strip().lower()
    if not spec:
        raise ValueError("empty window")
    units = {"d": "days", "h": "hours", "m": "minutes"}
    if spec[-1] in units:
        return timedelta(**{units[spec[-1]]: int(spec[:-1])})
    return timedelta(days=int(spec))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #
@dataclass
class Report:
    total: int
    new_entries: int
    new_task_types: int
    pruned: int
    top_types: Sequence[tuple[str, int, float, float]]
    redundancy_rate: float


def build_report(conn: sqlite3.Connection, window: timedelta = timedelta(days=1)) -> Report:
    since = iso(now() - window)

    total = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
    new_entries = conn.execute(
        "SELECT COUNT(*) FROM records WHERE created_at >= ?", (since,)
    ).fetchone()[0]

    prior_types = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT task_type FROM records WHERE created_at < ?", (since,)
        )
    }
    fresh_types = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT task_type FROM records WHERE created_at >= ?", (since,)
        )
    }
    new_task_types = len(fresh_types - prior_types)

    top_types = conn.execute(
        """
        SELECT task_type,
               COUNT(*)                                   AS n,
               AVG(steps)                                 AS avg_steps,
               AVG(duration_s)                            AS avg_dur
        FROM records
        GROUP BY task_type
        ORDER BY n DESC, task_type ASC
        LIMIT ?
        """,
        (TOP_N_TYPES,),
    ).fetchall()

    dupes = conn.execute(
        """
        SELECT COALESCE(SUM(n - 1), 0) FROM (
            SELECT COUNT(*) AS n FROM records
            WHERE archived = 0 GROUP BY task_type, summary
        )
        """
    ).fetchone()[0]
    redundancy_rate = (dupes / total) if total else 0.0

    pruned = conn.execute(
        "SELECT COUNT(*) FROM records WHERE archived = 1 AND created_at >= ?", (since,)
    ).fetchone()[0]

    return Report(
        total=total,
        new_entries=new_entries,
        new_task_types=new_task_types,
        pruned=pruned,
        top_types=top_types,
        redundancy_rate=redundancy_rate,
    )


def render_report(rep: Report) -> str:
    lines = [
        f"Knowledge base: {rep.total} records "
        f"(+{rep.new_entries} in last 24h, {rep.new_task_types} new task types)",
        f"Redundancy rate: {rep.redundancy_rate:.1%}",
        "",
        f"Top {min(TOP_N_TYPES, len(rep.top_types))} recurring task types:",
        f"  {'task_type':<32}{'count':>7}{'avg steps':>11}{'avg dur (s)':>13}",
    ]
    for task_type, n, avg_steps, avg_dur in rep.top_types:
        lines.append(
            f"  {task_type[:32]:<32}{n:>7}{avg_steps:>11.1f}{avg_dur:>13.1f}"
        )
    if not rep.top_types:
        lines.append("  (no records yet)")
    return "\n".join(lines)


def digest(rep: Report) -> str:
    """One-line digest for the cron log."""
    return (
        f"KB +{rep.new_entries} entries, "
        f"{rep.new_task_types} new task types, "
        f"{rep.pruned} pruned"
    )


def cmd_report(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    try:
        rep = build_report(conn, parse_window(args.window))
    finally:
        conn.close()
    if args.json:
        print(
            json.dumps(
                {
                    "total": rep.total,
                    "new_entries": rep.new_entries,
                    "new_task_types": rep.new_task_types,
                    "pruned": rep.pruned,
                    "redundancy_rate": rep.redundancy_rate,
                    "top_types": [
                        {"task_type": t, "count": n, "avg_steps": s, "avg_duration": d}
                        for t, n, s, d in rep.top_types
                    ],
                },
                indent=2,
            )
        )
    else:
        print(render_report(rep))
    return 0


# --------------------------------------------------------------------------- #
# promote
# --------------------------------------------------------------------------- #
def cmd_promote(args: argparse.Namespace) -> int:
    conn = connect(args.db)
    try:
        cur = conn.execute(
            "UPDATE records SET canonical = 1, weight = weight + ? WHERE id = ?",
            (args.bump, args.entry_id),
        )
        if cur.rowcount == 0:
            print(f"no such record: {args.entry_id}", file=sys.stderr)
            return 2
        conn.commit()
        row = conn.execute(
            "SELECT id, task_type, weight, canonical FROM records WHERE id = ?",
            (args.entry_id,),
        ).fetchone()
    finally:
        conn.close()
    print(
        f