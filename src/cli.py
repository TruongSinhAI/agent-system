```python
"""Knowledge-base subcommand group and task-planner integration.

Adds a `kb` command group to the CLI:

    kb add    --kind <kind> --trigger <str> --text <str>
    kb search <query> [--kind X] [--min-confidence 0.5]
    kb promote <id>
    kb retire <id>
    kb stats
    kb export --format json|md

`kb search` is wired into the task planner: the top-3 matching entries are
injected into the prompt before execution and each used entry has its hit
counter incremented.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

DEFAULT_DB = os.environ.get("KB_DB", "kb.sqlite3")
DEFAULT_TTL_DAYS = 30
DEFAULT_MIN_CONFIDENCE = 0.5
PLANNER_TOP_K = 3

KINDS = ("fact", "preference", "procedure", "constraint", "example")


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    id: int
    kind: str
    trigger: str
    text: str
    confidence: float
    status: str
    hits: int
    created_at: float
    last_hit_at: Optional[float]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    trigger     TEXT NOT NULL,
    text        TEXT NOT NULL,
    confidence  REAL NOT NULL DEFAULT 0.5,
    status      TEXT NOT NULL DEFAULT 'active',
    hits        INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    last_hit_at REAL
);
CREATE INDEX IF NOT EXISTS kb_entries_kind_idx ON kb_entries(kind, status);
"""


def connect(path: str = DEFAULT_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _row_to_entry(row: sqlite3.Row) -> KBEntry:
    return KBEntry(
        id=row["id"],
        kind=row["kind"],
        trigger=row["trigger"],
        text=row["text"],
        confidence=row["confidence"],
        status=row["status"],
        hits=row["hits"],
        created_at=row["created_at"],
        last_hit_at=row["last_hit_at"],
    )


def add_entry(conn: sqlite3.Connection, kind: str, trigger: str, text: str) -> KBEntry:
    if kind not in KINDS:
        raise SystemExit(f"invalid kind {kind!r}; expected one of {', '.join(KINDS)}")
    cur = conn.execute(
        "INSERT INTO kb_entries (kind, trigger, text, created_at) VALUES (?,?,?,?)",
        (kind, trigger, text, time.time()),
    )
    conn.commit()
    return get_entry(conn, cur.lastrowid)


def get_entry(conn: sqlite3.Connection, entry_id: int) -> KBEntry:
    row = conn.execute("SELECT * FROM kb_entries WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        raise SystemExit(f"no kb entry with id {entry_id}")
    return _row_to_entry(row)


def search_entries(
    conn: sqlite3.Connection,
    query: str,
    kind: Optional[str] = None,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    limit: int = 10,
) -> List[KBEntry]:
    """Rank active entries by overlap between query terms and trigger/text."""
    terms = [t for t in query.lower().split() if t]
    sql = "SELECT * FROM kb_entries WHERE status = 'active' AND confidence >= ?"
    params: List[object] = [min_confidence]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    rows = conn.execute(sql, params).fetchall()

    scored = []
    for row in rows:
        haystack = f"{row['trigger']} {row['text']}".lower()
        score = sum(1 for t in terms if t in haystack)
        if terms and score == 0:
            continue
        scored.append((score, row["confidence"], _row_to_entry(row)))
    scored.sort(key=lambda t: (-t[0], -t[1], t[2].id))
    return [e for _, _, e in scored[:limit]]


def promote_entry(conn: sqlite3.Connection, entry_id: int) -> KBEntry:
    entry = get_entry(conn, entry_id)
    conn.execute(
        "UPDATE kb_entries SET status = 'active', confidence = MIN(1.0, confidence + 0.2) WHERE id = ?",
        (entry_id,),
    )
    conn.commit()
    return get_entry(conn, entry_id)


def retire_entry(conn: sqlite3.Connection, entry_id: int) -> KBEntry:
    get_entry(conn, entry_id)
    conn.execute("UPDATE kb_entries SET status = 'retired' WHERE id = ?", (entry_id,))
    conn.commit()
    return get_entry(conn, entry_id)


def record_hit(conn: sqlite3.Connection, entry_id: int) -> None:
    conn.execute(
        "UPDATE kb_entries SET hits = hits + 1, last_hit_at = ? WHERE id = ?",
        (time.time(), entry_id),
    )
    conn.commit()


def stats(conn: sqlite3.Connection, ttl_days: int = DEFAULT_TTL_DAYS) -> dict:
    cutoff = time.time() - ttl_days * 86400
    rows = conn.execute(
        "SELECT kind, COUNT(*) AS n, AVG(confidence) AS avg_conf, SUM(hits) AS hits FROM kb_entries GROUP BY kind"
    ).fetchall()
    by_kind = {
        r["kind"]: {"count": r["n"], "avg_confidence": round(r["avg_conf"] or 0.0, 3), "hits": r["hits"] or 0}
        for r in rows
    }
    total = sum(v["count"] for v in by_kind.values())
    hits = sum(v["hits"] for v in by_kind.values())
    stale = conn.execute(
        "SELECT COUNT(*) AS n FROM kb_entries WHERE status = 'active' AND created_at < ?", (cutoff,)
    ).fetchone()["n"]
    return {
        "total_entries": total,
        "by_kind": by_kind,
        "avg_confidence": round(
            sum(v["avg_confidence"] * v["count"] for v in by_kind.values()) / total, 3
        ) if total else 0.0,
        "stale_count": stale,
        "ttl_days": ttl_days,
        "hit_count": hits,
    }


def export_entries(conn: sqlite3.Connection, fmt: str) -> str:
    rows = conn.execute("SELECT * FROM kb_entries ORDER BY id").fetchall()
    entries = [_row_to_entry(r) for r in rows]
    if fmt == "json":
        return json.dumps(
            [e.__dict__ for e in entries], indent=2, sort_keys=True, default=str
        )
    if fmt == "md":
        lines = ["# Knowledge Base", ""]
        for e in entries:
            lines.append(f"## [{e.kind}] #{e.id} — {e.trigger}")
            lines.append("")
            lines.append(e.text)
            lines.append("")
            lines.append(
                f"_confidence {e.confidence:.2f} · status {e.status} · hits {e.hits}_"
            )
            lines.append("")
        return "\n".join(lines)
    raise SystemExit(f"unsupported export format {fmt!r}; use json or md")


# --------------------------------------------------------------------------
# Planner integration
# --------------------------------------------------------------------------

def build_prompt(task: str, context: Sequence[KBEntry]) -> str:
    blocks = []
    for e in context:
        blocks.append(f"[{e.kind}] {e.trigger}: {e.text}")
    kb_block = "\n".join(blocks)
    if