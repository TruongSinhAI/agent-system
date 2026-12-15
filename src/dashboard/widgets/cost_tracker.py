"""
dashboards/cost_efficiency.py

Cost & Efficiency dashboard widget.

Renders four panels:
  1. Token spend per task category over 30 days ........ stacked area chart
  2. Task duration vs. outcome tier .................... scatter, top-right
                                                        quadrant highlighted
                                                        as optimization
                                                        candidates
  3. Top 5 most expensive recurring task signatures .... table with a
                                                        one-click
                                                        "add to knowledge base"
                                                        action
  4. Burn rate ......................................... 30-day spend
                                                        projection at current
                                                        volume

Backed by the `cost_events` table, populated by `instrument_model()` and
`instrument_tool()` -- wrappers that must be applied to *every* model and
tool invocation. See `instrument_all()` for the blanket wiring helper.
"""

from __future__ import annotations

import hashlib
import inspect
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from functools import wraps
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

try:  # pragma: no cover - DB driver is environment specific
    from sqlalchemy import create_engine, text
except ImportError:  # pragma: no cover
    create_engine = None
    text = None


# --------------------------------------------------------------------------
# 1. Storage: the `cost_events` table
# --------------------------------------------------------------------------

COST_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS cost_events (
    id              BIGSERIAL PRIMARY KEY,
    -- correlation -------------------------------------------------------
    trace_id        TEXT        NOT NULL,
    span_id         TEXT        NOT NULL,
    parent_span_id  TEXT,
    task_id         TEXT        NOT NULL,
    task_category   TEXT        NOT NULL,          -- e.g. 'research', 'codegen'
    task_signature  TEXT        NOT NULL,          -- normalized, recurring
    recurring_key   TEXT        NOT NULL,          -- signature + cadence bucket
    -- what was invoked --------------------------------------------------
    invocation_kind TEXT        NOT NULL,          -- 'model' | 'tool'
    provider        TEXT,
    model_name      TEXT,
    tool_name       TEXT,
    -- usage -------------------------------------------------------------
    input_tokens    INTEGER     NOT NULL DEFAULT 0,
    output_tokens   INTEGER     NOT NULL DEFAULT 0,
    cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    -- money -------------------------------------------------------------
    input_cost      NUMERIC(14,6) NOT NULL DEFAULT 0,
    output_cost     NUMERIC(14,6) NOT NULL DEFAULT 0,
    other_cost      NUMERIC(14,6) NOT NULL DEFAULT 0,
    total_cost      NUMERIC(14,6) NOT NULL DEFAULT 0,
    currency        CHAR(3)     NOT NULL DEFAULT 'USD',
    -- timing & outcome --------------------------------------------------
    started_at      TIMESTAMPTZ NOT NULL,
    duration_ms     INTEGER     NOT NULL DEFAULT 0,
    outcome_tier    SMALLINT,                     -- 0 best .. 4 worst
    retry_count     SMALLINT    NOT NULL DEFAULT 0,
    ok              BOOLEAN     NOT NULL DEFAULT TRUE,
    error_class     TEXT,
    -- extras ------------------------------------------------------------
    metadata        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS cost_events_started_idx
    ON cost_events (started_at DESC);
CREATE INDEX IF NOT EXISTS cost_events_category_idx
    ON cost_events (task_category, started_at DESC);
CREATE INDEX IF NOT EXISTS cost_events_signature_idx
    ON cost_events (task_signature, started_at DESC);
CREATE INDEX IF NOT EXISTS cost_events_task_idx
    ON cost_events (task_id);
CREATE INDEX IF NOT EXISTS cost_events_outcome_idx
    ON cost_events (outcome_tier, duration_ms);

-- Rollup used by panels 1 and 4.
CREATE MATERIALIZED VIEW IF NOT EXISTS cost_daily_category AS
SELECT
    date_trunc('day', started_at)                        AS day,
    task_category,
    SUM(input_tokens + output_tokens)                    AS tokens,
    SUM(total_cost)                                      AS cost,
    COUNT(*)                                             AS calls
FROM cost_events
WHERE started_at >= now() - INTERVAL '90 days'
GROUP BY 1, 2;

CREATE UNIQUE INDEX IF NOT EXISTS cost_daily_category_uk
    ON cost_daily_category (day, task_category);
"""


# --------------------------------------------------------------------------
# 2. Value objects
# --------------------------------------------------------------------------

class OutcomeTier(int, Enum):
    """Normalized outcome quality, 0 = best, 4 = worst."""

    IDEAL = 0
    ACCEPTED_WITH_MINOR_EDITS = 1
    ACCEPTED_AFTER_RETRY = 2
    REJECTED_THEN_REDONE = 3
    FAILED_OR_ABANDONED = 4


@dataclass
class CostEvent:
    trace_id: str
    task_id: str
    task_category: str
    task_signature: str
    invocation_kind: str
    started_at: datetime
    duration_ms: int
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    input_cost: Decimal = Decimal("0")
    output_cost: Decimal = Decimal("0")
    other_cost: Decimal = Decimal("0")
    provider: Optional[str] = None
    model_name: Optional[str] = None
    tool_name: Optional[str] = None
    outcome_tier: Optional[int] = None
    retry_count: int = 0
    ok: bool = True
    error_class: Optional[str] = None
    parent_span_id: Optional[str] = None
    span_id: str = field(default_factory=lambda: _new_span_id())
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def total_cost(self) -> Decimal:
        return self.input_cost + self.output_cost + self.other_cost

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens + self.cache_write_tokens


# Pricing table: (provider, model) -> USD per 1K tokens.
PRICING: Mapping[tuple[str, str], tuple[Decimal, Decimal]] = {
    ("anthropic", "claude-sonnet-4"): (Decimal("0.003"), Decimal("0.015")),
    ("anthropic", "claude-opus-4"): (Decimal("0.015"), Decimal("0.075")),
    ("openai", "gpt-4o"): (Decimal("0.0025"), Decimal("0.010")),
    ("openai", "gpt-4o-mini"): (Decimal("0.00015"), Decimal("0.0006")),
}

DEFAULT_PRICING = (Decimal("0.003"), Decimal("0.015"))


def _new_span_id() -> str:
    return hashlib.sha1(str(time.time_ns()).encode()).hexdigest()[:16]


def normalize_signature(raw: str) -> str:
    """Collapse a task description into a recurring signature.

    Strips ids, numbers, quoted literals and punctuation so that
    "Refactor 42 tests in auth/" and