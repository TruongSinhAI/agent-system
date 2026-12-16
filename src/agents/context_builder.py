```python
"""Retrieval-augmented task context.

Before each task, look up prior work in data/kb/index.sqlite:

  1. filter by task_type
  2. rank the most recent 500 candidates by embedding similarity
  3. inject the top-3 as a "Prior successful approaches" block
     in the system prompt

Injected context is capped at 800 tokens. Every retrieval logs the
entry_ids it returned so retrieval quality can be measured against the
outcome of the task.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

logger = logging.getLogger(__name__)

DB_PATH = Path("data/kb/index.sqlite")
CANDIDATE_WINDOW = 500
TOP_K = 3
MAX_INJECTED_TOKENS = 800
BLOCK_HEADER = "Prior successful approaches"


@dataclass
class KBEntry:
    entry_id: str
    task_type: str
    text: str
    embedding: Sequence[float]
    created_at: float = 0.0


@dataclass
class RetrievalResult:
    entries: list[KBEntry] = field(default_factory=list)
    entry_ids: list[str] = field(default_factory=list)
    tokens_injected: int = 0
    truncated: bool = False
    elapsed_ms: float = 0.0


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    if not na or not nb:
        return 0.0
    return dot / (na * nb)


def _estimate_tokens(text: str) -> int:
    # ~4 chars/token is close enough for a budget cap.
    return max(1, len(text) // 4)


def _connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_candidates(
    task_type: str,
    limit: int = CANDIDATE_WINDOW,
    db_path: Path = DB_PATH,
) -> list[KBEntry]:
    """Most recent `limit` entries for this task_type."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT entry_id, task_type, text, embedding, created_at
            FROM kb_entries
            WHERE task_type = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (task_type, limit),
        ).fetchall()
    finally:
        conn.close()

    return [
        KBEntry(
            entry_id=r["entry_id"],
            task_type=r["task_type"],
            text=r["text"],
            embedding=_deserialize(r["embedding"]),
            created_at=r["created_at"],
        )
        for r in rows
    ]


def _deserialize(raw) -> list[float]:
    if isinstance(raw, (bytes, bytearray)):
        import json

        return json.loads(raw.decode("utf-8"))
    if isinstance(raw, str):
        import json

        return json.loads(raw)
    return list(raw)


def retrieve(
    query_embedding: Sequence[float],
    task_type: str,
    db_path: Path = DB_PATH,
    top_k: int = TOP_K,
    max_tokens: int = MAX_INJECTED_TOKENS,
) -> RetrievalResult:
    started = time.perf_counter()
    result = RetrievalResult()

    candidates = fetch_candidates(task_type, db_path=db_path)
    if not candidates:
        logger.info("kb_retrieval task_type=%s candidates=0", task_type)
        return result

    ranked = sorted(
        candidates,
        key=lambda e: _cosine(query_embedding, e.embedding),
        reverse=True,
    )

    budget = max_tokens
    for entry in ranked[:top_k]:
        cost = _estimate_tokens(entry.text)
        if cost > budget:
            remaining = budget - _estimate_tokens(f"- {entry.entry_id}\n")
            if remaining <= 0:
                result.truncated = True
                break
            entry = KBEntry(
                entry_id=entry.entry_id,
                task_type=entry.task_type,
                text=entry.text[: remaining * 4],
                embedding=entry.embedding,
                created_at=entry.created_at,
            )
            cost = _estimate_tokens(entry.text)
            result.truncated = True

        result.entries.append(entry)
        result.entry_ids.append(entry.entry_id)
        result.tokens_injected += cost
        budget -= cost

    result.elapsed_ms = (time.perf_counter() - started) * 1000
    logger.info(
        "kb_retrieval task_type=%s candidates=%d retrieved=%d entry_ids=%s "
        "tokens=%d truncated=%s elapsed_ms=%.1f",
        task_type,
        len(candidates),
        len(result.entries),
        ",".join(result.entry_ids) or "-",
        result.tokens_injected,
        result.truncated,
        result.elapsed_ms,
    )
    return result


def render_block(result: RetrievalResult) -> str:
    if not result.entries:
        return ""
    lines = [BLOCK_HEADER + ":"]
    for entry in result.entries:
        lines.append(f"- [{entry.entry_id}] {entry.text}")
    return "\n".join(lines)


def build_system_prompt(
    base_prompt: str,
    query_embedding: Sequence[float],
    task_type: str,
    db_path: Path = DB_PATH,
) -> tuple[str, RetrievalResult]:
    result = retrieve(query_embedding, task_type, db_path=db_path)
    block = render_block(result)
    prompt = f"{base_prompt}\n\n{block}" if block else base_prompt
    return prompt, result


def log_outcome(entry_ids: Iterable[str], outcome: str, task_id: str = "") -> None:
    """Pair a retrieval with its outcome so quality can be measured."""
    logger.info(
        "kb_outcome task_id=%s outcome=%s entry_ids=%s",
        task_id,
        outcome,
        ",".join(entry_ids) or "-",
    )
```