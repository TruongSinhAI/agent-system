```python
"""Knowledge-base retrieval and update rules.

Rule 1 (retrieval, threshold-gated):
    Retrieve the top-k=3 knowledge entries only when BOTH conditions hold:
      a) the incoming task_type has at least 3 KB entries, AND
      b) the task's normalized tool-sequence prefix matches an existing pattern.
    Otherwise retrieval is skipped entirely.

Rule 2 (post-completion update):
    After task completion, if the task's tool sequence differs from the
    best-matching KB pattern AND the task scored >= 85 on quality, emit a
    `kb.update` proposal instead of silently overwriting the entry.

Every retrieval decision (hit / miss / skipped) is logged to
src/telemetry/store.db.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

TELEMETRY_DB = Path(__file__).resolve().parents[1] / "telemetry" / "store.db"

TOP_K = 3
MIN_KB_ENTRIES = 3
QUALITY_THRESHOLD = 85
PREFIX_MATCH_MIN_TOKENS = 2


# --------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS retrieval_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL    NOT NULL,
    task_id     TEXT    NOT NULL,
    task_type   TEXT    NOT NULL,
    decision    TEXT    NOT NULL,
    reason      TEXT    NOT NULL,
    kb_count    INTEGER NOT NULL,
    matched     INTEGER NOT NULL,
    latency_ms  REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_retrieval_log_task ON retrieval_log(task_id);
CREATE INDEX IF NOT EXISTS idx_retrieval_log_decision ON retrieval_log(decision);
"""


def _connect(db_path: Path = TELEMETRY_DB) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    return conn


def log_decision(
    *,
    task_id: str,
    task_type: str,
    decision: str,
    reason: str,
    kb_count: int,
    matched: int,
    latency_ms: float,
    db_path: Path = TELEMETRY_DB,
) -> None:
    """Persist a retrieval decision: 'hit', 'miss', or 'skipped'."""
    if decision not in {"hit", "miss", "skipped"}:
        raise ValueError(f"invalid decision {decision!r}")
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO retrieval_log "
            "(ts, task_id, task_type, decision, reason, kb_count, matched, latency_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), task_id, task_type, decision, reason, kb_count, matched, latency_ms),
        )


# --------------------------------------------------------------------------
# Normalization / matching helpers
# --------------------------------------------------------------------------

def normalize_tool_sequence(tools: Iterable[str]) -> list[str]:
    """Lower-case, strip arguments, drop duplicates of consecutive repeats."""
    out: list[str] = []
    for raw in tools:
        name = raw.split("(", 1)[0].strip().lower()
        if not name:
            continue
        if not out or out[-1] != name:
            out.append(name)
    return out


def prefix_matches(pattern: Sequence[str], seq: Sequence[str]) -> bool:
    """True when `pattern` is a prefix of `seq` with meaningful length."""
    if len(pattern) < PREFIX_MATCH_MIN_TOKENS:
        return False
    return len(seq) >= len(pattern) and list(seq[: len(pattern)]) == list(pattern)


# --------------------------------------------------------------------------
# Rule 1 — threshold-gated retrieval
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    entry_id: str
    task_type: str
    pattern: list[str]
    score: float = 0.0


@dataclass
class RetrievalResult:
    decision: str                      # 'hit' | 'miss' | 'skipped'
    entries: list[KBEntry] = field(default_factory=list)
    reason: str = ""


def retrieve(
    *,
    task_id: str,
    task_type: str,
    tools: Sequence[str],
    kb: list[KBEntry],
    db_path: Path = TELEMETRY_DB,
) -> RetrievalResult:
    started = time.perf_counter()
    seq = normalize_tool_sequence(tools)
    entries_for_type = [e for e in kb if e.task_type == task_type]

    def _finish(decision: str, reason: str, matched: int, entries: list[KBEntry]) -> RetrievalResult:
        log_decision(
            task_id=task_id,
            task_type=task_type,
            decision=decision,
            reason=reason,
            kb_count=len(entries_for_type),
            matched=matched,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            db_path=db_path,
        )
        return RetrievalResult(decision=decision, entries=entries, reason=reason)

    # Gate (a): enough KB entries for this task_type.
    if len(entries_for_type) < MIN_KB_ENTRIES:
        return _finish(
            "skipped",
            f"kb_entries={len(entries_for_type)} < {MIN_KB_ENTRIES}",
            0,
            [],
        )

    # Gate (b): normalized tool-sequence prefix matches an existing pattern.
    matched_entries = [e for e in entries_for_type if prefix_matches(e.pattern, seq)]
    if not matched_entries:
        return _finish("miss", "no_prefix_match", 0, [])

    top = sorted(matched_entries, key=lambda e: e.score, reverse=True)[:TOP_K]
    return _finish("hit", f"prefix_match_top{len(top)}", len(matched_entries), top)


# --------------------------------------------------------------------------
# Rule 2 — post-completion kb.update proposal
# --------------------------------------------------------------------------

@dataclass
class Proposal:
    kind: str                          # always 'kb.update'
    entry_id: str
    old_pattern: list[str]
    new_pattern: list[str]
    quality: float
    reason: str


def maybe_propose_update(
    *,
    task_id: str,
    best_match: KBEntry | None,
    tools: Sequence[str],
    quality: float,
) -> Proposal | None:
    """Emit a kb.update proposal; never overwrite silently."""
    if best_match is None:
        return None
    if quality < QUALITY_THRESHOLD:
        return None
    seq = normalize_tool_sequence(tools)
    if seq == list(best_match.pattern):
        return None
    return Proposal(
        kind="kb.update",
        entry_id=best_match.entry_id,
        old_pattern=list(best_match.pattern),
        new_pattern=seq,
        quality=quality,
        reason=f"sequence_diverges_and_quality={quality}>= {QUALITY_THRESHOLD}",
    )
```