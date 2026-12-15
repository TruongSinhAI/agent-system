```python
"""KB retrieval injection for task execution.

Before a task runs, the top-3 KB entries by embedding similarity to the task
prompt are injected into the system prompt under a `## Prior successful
approaches` block, capped at 600 tokens. Each injection is logged with the
entry IDs used and the eventual task outcome, so every entry accumulates a
retrieval-hit rate consumed by `kb prune`.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

TOP_K = 3
TOKEN_CAP = 600
BLOCK_HEADER = "## Prior successful approaches"
DB_PATH = Path(".kb/retrieval.sqlite3")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id          TEXT PRIMARY KEY,
    embedding   BLOB NOT NULL,
    body        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retrieval_log (
    ts          REAL NOT NULL,
    task_id     TEXT NOT NULL,
    entry_ids   TEXT NOT NULL,
    succeeded   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_retrieval_log_entries ON retrieval_log(task_id);
"""


@dataclass(frozen=True)
class KBEntry:
    id: str
    embedding: Sequence[float]
    body: str


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _trim_to_cap(bodies: list[str], cap: int) -> list[str]:
    kept: list[str] = []
    used = 0
    for body in bodies:
        cost = _approx_tokens(body)
        if used + cost > cap:
            remaining = cap - used
            if remaining > 0:
                kept.append(body[: remaining * 4])
            break
        kept.append(body)
        used += cost
    return kept


def retrieve(system_prompt: str, task_prompt: str, embed, entries: Iterable[KBEntry]) -> str:
    """Return the system prompt with the prior-approaches block injected."""
    query = embed(task_prompt)
    ranked = sorted(entries, key=lambda e: _cosine(query, e.embedding), reverse=True)
    top = ranked[:TOP_K]
    bodies = _trim_to_cap([e.body for e in top], TOKEN_CAP)
    if not bodies:
        return system_prompt
    block = "\n".join([BLOCK_HEADER, *bodies])
    return f"{system_prompt.rstrip()}\n\n{block}\n"


def log_retrieval(
    task_id: str,
    entry_ids: Sequence[str],
    succeeded: bool | None,
    *,
    db_path: Path = DB_PATH,
) -> None:
    """Record which entries were injected and whether the task succeeded."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT INTO retrieval_log (ts, task_id, entry_ids, succeeded) VALUES (?, ?, ?, ?)",
            (time.time(), task_id, json.dumps(list(entry_ids)), None if succeeded is None else int(succeeded)),
        )
        conn.commit()


def hit_rates(*, db_path: Path = DB_PATH) -> dict[str, float]:
    """Per-entry retrieval-hit rate: successes / injections."""
    rates: dict[str, float] = {}
    if not db_path.exists():
        return rates
    with sqlite3.connect(db_path) as conn:
        conn.executescript(_SCHEMA)
        rows = conn.execute("SELECT entry_ids, succeeded FROM retrieval_log").fetchall()
    hits: dict[str, int] = {}
    seen: dict[str, int] = {}
    for raw, succeeded in rows:
        for entry_id in json.loads(raw):
            seen[entry_id] = seen.get(entry_id, 0) + 1
            if succeeded:
                hits[entry_id] = hits.get(entry_id, 0) + 1
    for entry_id, total in seen.items():
        rates[entry_id] = hits.get(entry_id, 0) / total
    return rates
```