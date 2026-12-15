"""Task outcome classification, persistence, and reporting.

Replaces the legacy binary ``success: bool`` flag with a four-state outcome
enum, persists the raw state alongside a machine-readable reason code, and
renders "success rate" as a distribution rather than a single percentage.

DEGRADED is a first-class, alertable bucket: it fires when it exceeds
``DEGRADED_ALERT_THRESHOLD`` (5%) of daily volume.
"""

from __future__ import annotations

import enum
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Iterable, Mapping, Sequence


class Outcome(enum.Enum):
    """Four-state task outcome. Order is severity-ascending."""

    SUCCESS = "SUCCESS"
    DEGRADED = "DEGRADED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"

    @property
    def is_terminal(self) -> bool:
        return self in (Outcome.SUCCESS, Outcome.FAILED)

    @property
    def satisfied(self) -> bool:
        """True for outcomes that fully satisfy the task contract."""
        return self is Outcome.SUCCESS


class ReasonCode(enum.Enum):
    """Why a non-SUCCESS state was recorded. ``NONE`` only for SUCCESS."""

    NONE = "NONE"
    # DEGRADED causes
    RETRY_EXHAUSTED_BUT_RECOVERED = "RETRY_EXHAUSTED_BUT_RECOVERED"
    FALLBACK_PATH_TAKEN = "FALLBACK_PATH_TAKEN"
    EMPTY_RESULT = "EMPTY_RESULT"
    LATENCY_ABOVE_P95 = "LATENCY_ABOVE_P95"
    DEGRADED_DEPENDENCY = "DEGRADED_DEPENDENCY"
    PARTIAL_CACHE_HIT = "PARTIAL_CACHE_HIT"
    # PARTIAL causes
    SUBGOALS_INCOMPLETE = "SUBGOALS_INCOMPLETE"
    TIMELINE_TRUNCATED = "TIMELINE_TRUNCATED"
    SCOPE_REDUCED = "SCOPE_REDUCED"
    # FAILED causes
    EXCEPTION_UNHANDLED = "EXCEPTION_UNHANDLED"
    TIMEOUT = "TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    VALIDATION_REJECTED = "VALIDATION_REJECTED"
    CANCELLED = "CANCELLED"


DEGRADED_CAUSES = frozenset(
    {
        ReasonCode.RETRY_EXHAUSTED_BUT_RECOVERED,
        ReasonCode.FALLBACK_PATH_TAKEN,
        ReasonCode.EMPTY_RESULT,
        ReasonCode.LATENCY_ABOVE_P95,
        ReasonCode.DEGRADED_DEPENDENCY,
        ReasonCode.PARTIAL_CACHE_HIT,
    }
)

DEGRADED_ALERT_THRESHOLD = 0.05  # >5% of daily volume


@dataclass(frozen=True)
class TaskResult:
    """Raw outcome of a single task execution."""

    task_id: str
    task_class: str
    outcome: Outcome
    reason_code: ReasonCode
    latency_ms: float
    subgoals_total: int = 0
    subgoals_met: int = 0
    finished_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    def __post_init__(self) -> None:
        if self.outcome is Outcome.SUCCESS and self.reason_code is not ReasonCode.NONE:
            raise ValueError("SUCCESS must carry ReasonCode.NONE")
        if self.outcome is not Outcome.SUCCESS and self.reason_code is ReasonCode.NONE:
            raise ValueError("non-SUCCESS outcome requires a concrete reason code")


def classify(
    *,
    retried: bool,
    used_fallback: bool,
    result_empty: bool,
    latency_ms: float,
    p95_latency_ms: float,
    subgoals_total: int,
    subgoals_met: int,
    exception: BaseException | None = None,
) -> tuple[Outcome, ReasonCode]:
    """Derive the outcome state and reason code from execution signals.

    Precedence: FAILED > DEGRADED > PARTIAL > SUCCESS.
    """
    if exception is not None:
        return Outcome.FAILED, ReasonCode.EXCEPTION_UNHANDLED

    if subgoals_total and subgoals_met < subgoals_total:
        if subgoals_met == 0:
            return Outcome.FAILED, ReasonCode.SUBGOALS_INCOMPLETE
        return Outcome.PARTIAL, ReasonCode.SUBGOALS_INCOMPLETE

    if used_fallback:
        return Outcome.DEGRADED, ReasonCode.FALLBACK_PATH_TAKEN
    if retried:
        return Outcome.DEGRADED, ReasonCode.RETRY_EXHAUSTED_BUT_RECOVERED
    if result_empty:
        return Outcome.DEGRADED, ReasonCode.EMPTY_RESULT
    if latency_ms > p95_latency_ms:
        return Outcome.DEGRADED, ReasonCode.LATENCY_ABOVE_P95

    return Outcome.SUCCESS, ReasonCode.NONE


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_outcomes (
    task_id        TEXT PRIMARY KEY,
    task_class     TEXT NOT NULL,
    outcome        TEXT NOT NULL CHECK (outcome IN
                   ('SUCCESS','DEGRADED','PARTIAL','FAILED')),
    reason_code    TEXT NOT NULL,
    latency_ms     REAL NOT NULL,
    subgoals_total INTEGER NOT NULL DEFAULT 0,
    subgoals_met   INTEGER NOT NULL DEFAULT 0,
    finished_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes_day ON task_outcomes (finished_at, outcome);
"""


def open_db(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA)
    return conn


def persist(conn: sqlite3.Connection, result: TaskResult) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO task_outcomes "
        "(task_id, task_class, outcome, reason_code, latency_ms,"
        " subgoals_total, subgoals_met, finished_at) VALUES (?,?,?,?,?,?,?,?)",
        (
            result.task_id,
            result.task_class,
            result.outcome.value,
            result.reason_code.value,
            result.latency_ms,
            result.subgoals_total,
            result.subgoals_met,
            result.finished_at.isoformat(),
        ),
    )
    conn.commit()


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Distribution:
    counts: Mapping[Outcome, int]
    total: int

    def share(self, outcome: Outcome) -> float:
        return 0.0 if self.total == 0 else self.counts[outcome] / self.total

    def render(self) -> str:
        """Success rate as a distribution, not a single percentage."""
        if self.total == 0:
            return "no tasks recorded"
        parts = [
            f"{o.value} {self.counts[o]} ({self.share(o) * 100:.1f}%)"
            for o in Outcome
        ]
        return " | ".join(parts)


def summarize(conn: sqlite3.Connection, day: date) -> Distribution:
    rows = conn.execute(
        "SELECT outcome FROM task_outcomes WHERE date(finished_at) = ?",
        (day.isoformat(),),
    ).fetchall()
    counts = Counter(Outcome(r[0]) for r in rows)
    return Distribution({o: counts.get(o, 0) for o in Outcome}, sum(counts.values()))


def reason_breakdown(
    conn: sqlite3.Connection, day: date, outcome: Outcome
) -> Mapping[ReasonCode, int]:
    rows = conn.execute(
        "SELECT reason_code FROM task_outcomes "
        "WHERE date(finished_at) = ? AND outcome = ?",
        (day.isoformat(), outcome.value),
    ).fetchall()
    return Counter(ReasonCode(r[0]) for r in rows)


def degraded_alert(conn: sqlite3.Connection, day: date) -> str | None:
    """Fire when DEGRADED exceeds 5% of daily volume."""
    dist = summarize(conn, day)
    if dist.total == 0:
        return None
    share = dist.share(Outcome.DEGRADED)
    if share > DEGRADED_ALERT_THRESHOLD:
        top = reason_breakdown(conn, day, Outcome.DEGRADED).most_common(3)
        detail = ", ".