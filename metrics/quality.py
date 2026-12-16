"""Soft-failure scoring layer for agent task evaluation.

A 100% binary success rate carries almost no information: it cannot distinguish
a clean first-try completion from one that needed four retries, three swallowed
tool errors, a replan loop, an expensive token burn, or a human undo afterwards.
This module adds a continuous quality telemetry layer on top of the binary
outcome, recording four non-binary dimensions per task:

  1. latency p50/p95        -- wall-clock duration vs. the intent's own spread
  2. token/cost per task    -- tokens_in/tokens_out and USD spend per execution
  3. retry_or_replan_count  -- re-invocations of a step plus full replans
  4. human_override_or_undo_flag -- a human edited, re-issued or undid the result

Per task we record:
  * retries_used            -- re-invocations of the same logical step
  * replan_count            -- full plan re-derivations for the same task
  * tool_error_count        -- non-fatal tool failures (fatal ones still fail)
  * latency_ms              -- wall-clock task duration
  * latency_p50 / p95       -- the intent's historical latency baselines
  * latency_norm            -- latency_ms relative to the p50/p95 of that intent
  * tokens_in / tokens_out  -- model token consumption
  * cost_usd                -- USD spend for the execution
  * cost_norm               -- cost relative to COST_SATURATION_USD
  * output_length_anomaly   -- length far outside the intent's historical spread
  * human_override_flag     -- a human edited / re-issued the task result
  * undo_flag               -- a human rolled the task result back

  quality_score = 1 - (0.25*retry_norm + 0.25*latency_norm + 0.20*cost_norm
                       + 0.15*error_norm + 0.10*replan_norm
                       + 0.05*override)

A daily ``quality_trend`` series is emitted alongside ``success_rate``, and the
series is exposed through ``metrics report --window 7d`` plus a dashboard widget
that renders a 7-day sparkline per dimension and a 'silent failure' list of
tasks where ``replan_count > 0`` or ``override = true`` despite ``success=true``.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Weights
# ---------------------------------------------------------------------------

WEIGHT_RETRY = 0.25
WEIGHT_LATENCY = 0.25
WEIGHT_COST = 0.20
WEIGHT_ERROR = 0.15
WEIGHT_REPLAN = 0.10
WEIGHT_OVERRIDE = 0.05

assert (
    abs(
        WEIGHT_RETRY
        + WEIGHT_LATENCY
        + WEIGHT_COST
        + WEIGHT_ERROR
        + WEIGHT_REPLAN
        + WEIGHT_OVERRIDE
        - 1.0
    )
    < 1e-9
)

# Retry / replan / error counts saturate here: anything at or beyond is "fully bad".
RETRY_SATURATION = 5
REPLAN_SATURATION = 3
ERROR_SATURATION = 5

# Latency is normalised against the intent's p95, with p50 as the "free" floor.
LATENCY_P50_FRACTION = 1.0
LATENCY_P95_FRACTION = 3.0

# Cost saturates on an absolute per-task budget so a cheap intent cannot hide
# an expensive one behind its own low baseline.
COST_SATURATION_USD = 0.50

# Output length anomaly thresholds (multiplicative, vs. intent median).
LENGTH_LOW_RATIO = 0.25
LENGTH_HIGH_RATIO = 4.0

QUALITY_FLOOR = 0.0
QUALITY_CEIL = 1.0

# A task is "soft-failed" when it succeeded but quality is poor.
SOFT_FAILURE_THRESHOLD = 0.6

# Default reporting window for `metrics report`.
DEFAULT_WINDOW = "7d"

# Sparkline ramp, low -> high.
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass
class TaskRecord:
    """Raw inputs for a single task execution."""

    task_id: str
    intent: str
    success: bool
    latency_ms: float
    retries_used: int = 0
    replan_count: int = 0
    tool_error_count: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    output_length: int = 0
    human_override_flag: bool = False
    undo_flag: bool = False
    occurred_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    @property
    def day(self) -> date:
        return self.occurred_at.date()

    @property
    def override(self) -> bool:
        """Override dimension fires on a human edit *or* an undo."""
        return self.human_override_flag or self.undo_flag

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def silent_failure(self)