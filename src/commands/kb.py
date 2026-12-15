```python
"""kb — knowledge-base CLI subcommand group.

Subcommands
-----------
kb promote <task_id>          Write a finished task's plan into the knowledge base.
kb recall --query <text>      Return matching entries ranked by tag + semantic similarity.
kb stats                      Entry count, top-10 hit_count entries, stale entries.
kb prune --dry-run            List candidates for removal.

`kb recall` is wired into the task planner: the top-3 matches are injected as
context before planning.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_DB = Path.home() / ".kb" / "kb.sqlite3"
STALE_DAYS = 30
RECALL_TOP_K_DEFAULT = 5
PLANNER_INJECT_TOP_N = 3
TAG_WEIGHT = 0.6
SEM_WEIGHT = 0.4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    plan        TEXT    NOT NULL,
    tags        TEXT    NOT NULL DEFAULT '',
    tokens      TEXT    NOT NULL DEFAULT '',
    hit_count   INTEGER NOT NULL DEFAULT 0,
    created_at  REAL    NOT NULL,
    last_hit_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_task   ON kb_entries(task_id);
CREATE INDEX IF NOT EXISTS idx_kb_hits   ON kb_entries(hit_count DESC);
CREATE INDEX IF NOT EXISTS idx_kb_last   ON kb_entries(last_hit_at);
"""

_TOKEN_RE = re.compile(r"[a-z0-9]+")


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #
def open_db(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def bag(tokens: Iterable[str]) -> Counter:
    return Counter(tokens)


def cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    common = set(a) & set(b)
    dot = sum(a[t] * b[t] for t in common)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# entries
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    id: int
    task_id: str
    title: str
    plan: str
    tags: list[str]
    tokens: Counter
    hit_count: int
    created_at: float
    last_hit_at: float
    score: float = 0.0

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Entry":
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            title=row["title"],
            plan=row["plan"],
            tags=[t for t in row["tags"].split(",") if t],
            tokens=bag(tokenize(f'{row["title"]} {row["plan"]}')),
            hit_count=row["hit_count"],
            created_at=row["created_at"],
            last_hit_at=row["last_hit_at"],
        )

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "title": self.title,
            "plan": self.plan,
            "tags": self.tags,
            "hit_count": self.hit_count,
            "score": round(self.score, 4),
        }


@dataclass
class RecallResult:
    query: str
    entries: list[Entry] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# operations
# --------------------------------------------------------------------------- #
def promote(conn: sqlite3.Connection, task_id: str, title: str, plan: str,
            tags: Sequence[str] = ()) -> int:
    now = time.time()
    cur = conn.execute(
        "INSERT INTO kb_entries (task_id, title, plan, tags, tokens, hit_count,"
        " created_at, last_hit_at) VALUES (?,?,?,?,?,0,?,?)",
        (task_id, title, plan, ",".join(tags), " ".join(tokenize(f"{title} {plan}")),
         now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def recall(conn: sqlite3.Connection, query: str, top_k: int = RECALL_TOP_K_DEFAULT,
           bump: bool = True) -> RecallResult:
    q_tags = set(tokenize(query))
    q_bag = bag(tokenize(query))
    rows = conn.execute("SELECT * FROM kb_entries").fetchall()
    scored: list[Entry] = []
    for row in rows:
        e = Entry.from_row(row)
        tag_overlap = len(q_tags & set(e.tags)) / len(q_tags) if q_tags else 0.0
        sem = cosine(q_bag, e.tokens)
        e.score = TAG_WEIGHT * tag_overlap + SEM_WEIGHT * sem
        scored.append(e)
    scored.sort(key=lambda e: (-e.score, -e.hit_count, e.id))
    hits = [e for e in scored[:top_k] if e.score > 0.0]
    if bump and hits:
        now = time.time()
        conn.executemany(
            "UPDATE kb_entries SET hit_count = hit_count + 1, last_hit_at = ? WHERE id = ?",
            [(now, e.id) for e in hits],
        )
        conn.commit()
    return RecallResult(query=query, entries=hits)


def stats(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM kb_entries").fetchone()["n"]
    top = conn.execute(
        "SELECT * FROM kb_entries ORDER BY hit_count DESC, id ASC LIMIT 10"
    ).fetchall()
    cutoff = time.time() - STALE_DAYS * 86400
    stale = conn.execute(
        "SELECT * FROM kb_entries WHERE last_hit_at < ? ORDER BY last_hit_at ASC",
        (cutoff,),
    ).fetchall()
    return {
        "entry_count": total,
        "top_hits": [
            {"id": r["id"], "task_id": r["task_id"], "title": r["title"],
             "hit_count": r["hit_count"]}
            for r in top
        ],
        "stale": [
            {"id": r["id"], "task_id": r["task_id"], "title": r["title"],
             "days_since_hit": round((cutoff + STALE_DAYS * 86400 - r["last_hit_at"]) / 86400, 1)}
            for r in stale
        ],
    }


def prune_candidates(conn: sqlite3.Connection) -> list[Entry]:
    cutoff = time.time() - STALE_DAYS * 86400
    rows = conn.execute(
        "SELECT * FROM kb_entries WHERE hit_count = 0 OR last_hit_at < ? "
        "ORDER BY last_hit_at ASC",
        (cutoff,),
    ).fetchall()
    return [Entry.from_row(r) for r in rows]


def prune(conn: sqlite3.Connection, dry_run: bool = True) -> list[int]:
    candidates = prune_candidates(conn)
    if dry_run or not candidates:
        return [e.id for e in candidates]
    conn.executemany("DELETE FROM kb_entries WHERE id = ?", [(e.id,) for e in candidates])
    conn.commit()
    return [e.id for e in candidates]


# --------------------------------------------------------------------------- #
# planner wiring
# --------------------------------------------------------------------------- #
def plan_task(conn: sqlite3.Connection, task_id: str, description: str,
              top_n: int = PLANNER_INJECT_TOP_N) -> dict:
    """Plan a task, injecting the top-N kb recalls as context before planning."""
    context = recall(conn, description, top_k=top_n