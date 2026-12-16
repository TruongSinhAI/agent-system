"""
learning_agent.py

Post-task LearningAgent.

Fires asynchronously after every successful task. Extracts a signature
(task_type, inputs_hash, tool_sequence, duration, output_signature) and
appends it to the `patterns` table. When a (task_type, tool_sequence) triad
has been observed >= 3 times, an entry is auto-promoted into the KB with
type 'procedure' and confidence proportional to the occurrence count.

Deduplication is performed on `inputs_hash`. A nightly consolidation pass
merges near-duplicate procedures in the KB.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

PROMOTION_THRESHOLD = 3          # occurrences of a triad needed to promote
CONFIDENCE_FLOOR = 0.50          # confidence at exactly the threshold
CONFIDENCE_CEILING = 0.99        # confidence cap
CONFIDENCE_SATURATION = 25       # occurrence count at which confidence saturates
NEAR_DUPLICATE_SIMILARITY = 0.85 # jaccard threshold for merging procedures
CONSOLIDATION_INTERVAL = 24 * 3600  # nightly
QUEUE_MAXSIZE = 1024


# --------------------------------------------------------------------------
# Value objects
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class TaskSignature:
    """Everything the LearningAgent learns from a single successful task."""

    task_type: str
    inputs_hash: str
    tool_sequence: Tuple[str, ...]
    duration: float
    output_signature: str
    observed_at: float = field(default_factory=time.time)

    @property
    def triad(self) -> Tuple[str, Tuple[str, ...]]:
        return (self.task_type, self.tool_sequence)


@dataclass
class KBEntry:
    entry_id: str
    entry_type: str            # 'procedure'
    task_type: str
    tool_sequence: Tuple[str, ...]
    confidence: float
    occurrences: int
    created_at: float
    updated_at: float
    payload: Dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _hash_inputs(inputs: Any) -> str:
    blob = json.dumps(inputs, sort_keys=True, default=repr).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _hash_output(output: Any) -> str:
    blob = json.dumps(output, sort_keys=True, default=repr).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _jaccard(a: Sequence[str], b: Sequence[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / len(sa | sb)


def _confidence_for(occurrences: int) -> float:
    if occurrences <= PROMOTION_THRESHOLD:
        return CONFIDENCE_FLOOR
    span = max(CONFIDENCE_SATURATION - PROMOTION_THRESHOLD, 1)
    frac = (occurrences - PROMOTION_THRESHOLD) / span
    return round(min(CONFIDENCE_CEILING, CONFIDENCE_FLOOR + frac * (CONFIDENCE_CEILING - CONFIDENCE_FLOOR)), 4)


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS patterns (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type      TEXT    NOT NULL,
    inputs_hash    TEXT    NOT NULL UNIQUE,
    tool_sequence  TEXT    NOT NULL,
    duration       REAL    NOT NULL,
    output_sig     TEXT    NOT NULL,
    occurrences    INTEGER NOT NULL DEFAULT 1,
    first_seen     REAL    NOT NULL,
    last_seen      REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_patterns_triad ON patterns (task_type, tool_sequence);

CREATE TABLE IF NOT EXISTS kb (
    entry_id      TEXT PRIMARY KEY,
    entry_type    TEXT NOT NULL,
    task_type     TEXT NOT NULL,
    tool_sequence TEXT NOT NULL,
    confidence    REAL NOT NULL,
    occurrences   INTEGER NOT NULL,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    payload       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_triad ON kb (task_type, tool_sequence);

CREATE TABLE IF NOT EXISTS consolidation_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at     REAL NOT NULL,
    merged     INTEGER NOT NULL,
    detail     TEXT
);
"""


class PatternStore:
    """SQLite-backed `patterns` table with inputs_hash dedup."""

    def __init__(self, path: str = "learning.db") -> None:
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def record(self, sig: TaskSignature) -> int:
        """Insert or fold into an existing row. Returns total occurrences."""
        seq = ",".join(sig.tool_sequence)
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "SELECT id, occurrences FROM patterns WHERE inputs_hash = ?",
                (sig.inputs_hash,),
            )
            row = cur.fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO patterns (task_type, inputs_hash, tool_sequence,"
                    " duration, output_sig, occurrences, first_seen, last_seen)"
                    " VALUES (?,?,?,?,?,1,?,?)",
                    (sig.task_type, sig.inputs_hash, seq, sig.duration,
                     sig.output_signature, now, now),
                )
                self._conn.commit()
                return 1
            self._conn.execute(
                "UPDATE patterns SET occurrences = occurrences + 1, last_seen = ?,"
                " duration = ?, output_sig = ? WHERE id = ?",
                (now, sig.duration, sig.output_signature, row["id"]),
            )
            self._conn.commit()
            return int(row["occurrences"]) + 1

    def triad_counts(self) -> List[Tuple[str, Tuple[str, ...], int]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT task_type, tool_sequence, SUM(occurrences) AS n"
                " FROM patterns GROUP BY task_type, tool_sequence"
            )
            return [(r["task_type"], tuple(r["tool_sequence"].split(",") if r["tool_sequence"] else ()), int(r["n"]))
                    for r in cur.fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# --------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------

class LearningAgent:
    """
    Async, fire-and-forget learner.

    Usage:
        agent = LearningAgent("learning.db")
        agent.start()
        agent.observe(result)      # non-blocking, never raises into caller
        ...
        await agent.stop()
    """

    def __init__(
        self,
        db_path: str = "learning.db",
        *,
        threshold: int = PROMOTION_THRESHOLD,
        kb_sink: Optional[Callable[[KBEntry], None]] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        self._store = PatternStore(db_path)
        self._threshold = threshold
        self._kb_sink = kb_sink
        self._queue: asyncio.Queue[TaskSignature] = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        self._loop = loop
        self._worker: Optional[asyncio.Task] = None
        self._consolidator: Optional[asyncio.Task] = None
        self._kb: Dict[str, KBEntry] = {}
        self._stopping = asyncio.Event()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.ensure_future(self._run())
            self._consolidator = asyncio.ensure_future(self._nightly_loop())

    async def stop(self) -> None:
        self._stopping.set()
        for task in (self._worker, self._consolidator):
            if task and not task.done():
                task.cancel()
                try:
                    await task
               