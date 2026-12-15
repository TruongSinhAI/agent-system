```python
"""Learning & Quality dashboard panel.

Renders four panels for the "Learning & Quality" widget:

1. Knowledge Coverage    -- share of today's tasks carrying >=1 KB citation,
                            with a 30-day sparkline.
2. Verification Health   -- count of ``verification_mismatch`` events plus the
                            ratio of self-reported to independently-verified
                            successes.
3. Latency & Cost        -- p50/p95 task duration and token cost (replaces the
                            single historical average).
4. KB Growth             -- new entries/day, merge-vs-create ratio, and the
                            top-5 most-pruned KB candidates.

Exposed as:

    python -m cli.main dashboard --panel quality

and mounted as the first tile of the main dashboard via :func:`register`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

# --------------------------------------------------------------------------- #
# Panel metadata
# --------------------------------------------------------------------------- #

PANEL_NAME = "quality"
PANEL_ALIASES = frozenset({"quality", "learning", "learning-quality", "lq"})
PANEL_TITLE = "Learning & Quality"
COVERAGE_WINDOW_DAYS = 30
TREND_WINDOW_DAYS = 7
TOP_PRUNED_LIMIT = 5

# --------------------------------------------------------------------------- #
# Metric containers
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskRecord:
    """Minimal task shape consumed by the quality panel."""

    task_id: str
    started_at: date
    duration_ms: float | None = None
    token_cost: float | None = None
    kb_citations: Sequence[str] = field(default_factory=tuple)
    self_reported_success: bool = False
    independently_verified: bool = False


@dataclass(frozen=True)
class VerificationEvent:
    """An event emitted by the verification pipeline."""

    kind: str
    occurred_on: date
    task_id: str | None = None


@dataclass(frozen=True)
class KBEntry:
    """A knowledge-base entry."""

    entry_id: str
    title: str
    created_on: date
    origin: str  # "create" | "merge"
    prune_count: int = 0