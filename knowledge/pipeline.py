"""Post-task knowledge ingestion stage.

Runs automatically after every task reaches status=success. Serializes the task
spec, the tool-call sequence, the final artifact path and the runtime cost into a
KnowledgeEntry, then upserts it into the knowledge store (SQLite + vector index)
with deduplication by intent-embedding cosine similarity.

Previously this stage did not exist: 33 successful tasks produced 0 entries and
100% of the learning signal was discarded.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

SIMILARITY_THRESHOLD = 0.92


@dataclass
class KnowledgeEntry:
    task_type: str
    intent_embedding: list[float]
    plan_steps: list[str]
    tools_used: list[str]
    duration_ms: int
    token_cost: int
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    # provenance carried alongside the entry, not part of the dedup key
    task_spec: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    artifact_path: str = ""


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class KnowledgeStore:
    """SQLite rows + an in-process vector index over intent embeddings."""

    def __init__(self, path: str = "knowledge.db") -> None:
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS knowledge_entries (
                id              TEXT PRIMARY KEY,
                task_type       TEXT NOT NULL,
                plan_steps      TEXT NOT NULL,
                tools_used      TEXT NOT NULL,
                duration_ms     INTEGER NOT NULL,
                token_cost      INTEGER NOT NULL,
                created_at      TEXT NOT NULL,
                task_spec       TEXT NOT NULL,
                tool_calls      TEXT NOT NULL,
                artifact_path   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS vectors (
                entry_id        TEXT PRIMARY KEY,
                embedding       TEXT NOT NULL,
                FOREIGN KEY (entry_id) REFERENCES knowledge_entries (id)
            );
            CREATE INDEX IF NOT EXISTS idx_entries_task_type
                ON knowledge_entries (task_type);
            """
        )
        self.conn.commit()

    def find_near_duplicate(self, embedding: Sequence[float]) -> str | None:
        for row in self.conn.execute("SELECT entry_id, embedding FROM vectors"):
            if cosine_similarity(embedding, json.loads(row[1])) > SIMILARITY_THRESHOLD:
                return row[0]
        return None

    def upsert(self, entry: KnowledgeEntry) -> str:
        existing = self.find_near_duplicate(entry.intent_embedding)
        entry_id = existing or uuid.uuid4().hex
        self.conn.execute(
            """
            INSERT INTO knowledge_entries
                (id, task_type, plan_steps, tools_used, duration_ms, token_cost,
                 created_at, task_spec, tool_calls, artifact_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                task_type     = excluded.task_type,
                plan_steps    = excluded.plan_steps,
                tools_used    = excluded.tools_used,
                duration_ms   = excluded.duration_ms,
                token_cost    = excluded.token_cost,
                created_at    = excluded.created_at,
                task_spec     = excluded.task_spec,
                tool_calls    = excluded.tool_calls,
                artifact_path = excluded.artifact_path
            """,
            (
                entry_id,
                entry.task_type,
                json.dumps(entry.plan_steps),
                json.dumps(entry.tools_used),
                entry.duration_ms,
                entry.token_cost,
                entry.created_at,
                json.dumps(entry.task_spec),
                json.dumps(entry.tool_calls),
                entry.artifact_path,
            ),
        )
        self.conn.execute(
            """
            INSERT INTO vectors (entry_id, embedding) VALUES (?, ?)
            ON CONFLICT(entry_id) DO UPDATE SET embedding = excluded.embedding
            """,
            (entry_id, json.dumps(entry.intent_embedding)),
        )
        self.conn.commit()
        return entry_id

    def count(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM knowledge_entries"
        ).fetchone()[0]


def build_entry(
    task_spec: dict[str, Any],
    tool_calls: Iterable[dict[str, Any]],
    artifact_path: str,
    duration_ms: int,
    token_cost: int,
    intent_embedding: list[float],
) -> KnowledgeEntry:
    calls = list(tool_calls)
    return KnowledgeEntry(
        task_type=task_spec.get("task_type", "unknown"),
        intent_embedding=intent_embedding,
        plan_steps=list(task_spec.get("plan_steps", [])),
        tools_used=[c["tool"] for c in calls if "tool" in c],
        duration_ms=duration_ms,
        token_cost=token_cost,
        task_spec=task_spec,
        tool_calls=calls,
        artifact_path=artifact_path,
    )


def ingest_on_success(
    store: KnowledgeStore,
    task_spec: dict[str, Any],
    tool_calls: Iterable[dict[str, Any]],
    artifact_path: str,
    duration_ms: int,
    token_cost: int,
    intent_embedding: list[float],
) -> str | None:
    """Hook invoked by the task runner. No-op unless status == success."""
    if task_spec.get("status") != "success":
        return None
    entry = build_entry(
        task_spec, tool_calls, artifact_path, duration_ms, token_cost, intent_embedding
    )
    return store.upsert(entry)