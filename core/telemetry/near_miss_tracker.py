```python
"""
telemetry/near_misses.py

Near-miss capture for the task executor.

Rationale
---------
The standing success metric is `failed_tasks == 0`. Under that metric a task
that burns 6x its budget, thrashes on retries, gets bounced by rate limits, or
has to be re-prompted by a human is indistinguishable from a clean run. It
"succeeded". So friction telemetry is the only remaining improvement signal.

This module instruments the executor to record *near-misses* -- tasks that
finished without failing but were measurably expensive or fragile -- and turns
repetition of those near-misses into a hardening signal.

Detected friction conditions (any one is enough to emit a record):
  1. duration        -- task took > 2x the p90 duration for its type
  2. token_budget    -- task used > 2x the p90 token budget for its type
  3. tool_budget     -- task made > 2x the p90 tool-call count for its type
  4. tool_retry      -- any single tool call required a retry
  5. permission_block-- task hit a permission / authorization block
  6. rate_limit_block-- task hit a rate-limit / quota block
  7. user_reprompt    -- task was re-prompted by the user

Output: `telemetry/near_misses.jsonl`, one JSON object per line:
    {task_id, signature, friction_type, waste_multiplier}

Standing rule (auto-hardening):
    Any signature appearing in near-misses >= 3 times per rolling 7 days is
    auto-flagged `needs_hardening` and pinned to the top of the weekly review
    queue, even though the task "succeeded".
"""

from __future__ import annotations

import json
import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

TELEMETRY_DIR = Path(os.environ.get("TELEMETRY_DIR", "telemetry"))
NEAR_MISS_FILE = TELEMETRY_DIR / "near_misses.jsonl"
HARDENING_QUEUE_FILE = TELEMETRY_DIR / "hardening_queue.json"

# Friction thresholds.
DURATION_MULTIPLIER = 2.0        # > 2x p90 duration for the task type
TOKEN_MULTIPLIER = 2.0           # > 2x p90 token budget for the task type
TOOL_CALL_MULTIPLIER = 2.0       # > 2x p90 tool-call count for the task type

# Standing rule.
HARDENING_THRESHOLD = 3          # near-miss records ...
HARDENING_WINDOW_SECONDS = 7 * 24 * 3600   # ... per rolling week

# p90 baselines are computed over a rolling window of recent completions.
BASELINE_WINDOW = 200

# Friction type identifiers.
FRICTION_DURATION = "duration_outlier"
FRICTION_TOKENS = "token_budget_exceeded"
FRICTION_TOOL_CALLS = "tool_budget_exceeded"
FRICTION_TOOL_RETRY = "tool_call_retry"
FRICTION_PERMISSION = "permission_block"
FRICTION_RATE_LIMIT = "rate_limit_block"
FRICTION_REPROMPT = "user_reprompt"

ALL_FRICTION_TYPES = (
    FRICTION_DURATION,
    FRICTION_TOKENS,
    FRICTION_TOOL_CALLS,
    FRICTION_TOOL_RETRY,
    FRICTION_PERMISSION,
    FRICTION_RATE_LIMIT,
    FRICTION_REPROMPT,
)

# A task can trip several conditions at once. These are ranked so the emitted
# record carries the most actionable friction_type; the full set is preserved
# in `friction_types` and `waste_multiplier` is the max across all of them.
FRICTION_SEVERITY = [
    FRICTION_PERMISSION,
    FRICTION_RATE_LIMIT,
    FRICTION_TOOL_RETRY,
    FRICTION_REPROMPT,
    FRICTION_TOKENS,
    FRICTION_TOOL_CALLS,
    FRICTION_DURATION,
]


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class ToolCallRecord:
    """One tool invocation observed by the executor."""

    name: str
    attempts: int = 1
    retried: bool = False
    blocked: Optional[str] = None  # "permission" | "rate_limit" | None


@dataclass
class TaskOutcome:
    """What the executor knows about a task once it finishes (successfully)."""

    task_id: str
    signature: str
    task_type: str
    duration_s: float
    tokens: int
    tool_calls: List[ToolCallRecord] = field(default_factory=list)
    user_reprompts: int = 0
    failed: bool = False

    # ---- derived helpers -------------------------------------------------- #

    @property
    def tool_call_count(self) -> int:
        return sum(max(1, tc.attempts) for tc in self.tool_calls)

    @property
    def had_tool_retry(self) -> bool:
        return any(tc.retried or tc.attempts > 1 for tc in self.tool_calls)

    @property
    def blocked_by(self) -> Optional[str]:
        """Return the first blocking reason observed, if any."""
        for tc in self.tool_calls:
            if tc.blocked in ("permission", "rate_limit"):
                return tc.blocked
        return None


# --------------------------------------------------------------------------- #
# p90 baselines
# --------------------------------------------------------------------------- #


def _percentile_90(values: List[float]) -> Optional[float]:
    """Nearest-rank p90. Returns None for an empty sample."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = max(0, min(len(ordered) - 1, int(round(0.9 * (len(ordered) - 1)))))
    return float(ordered[rank])


class BaselineTracker:
    """
    Rolling p90 baselines per task type for duration, tokens, and tool calls.

    Baselines are kept per `task_type` (the coarse "type" of work) so that a
    cheap lookup task does not drag down the p90 of a long research task.
    """

    def __init__(self, window: int = BASELINE_WINDOW) -> None:
        self._window = window
        self._durations: Dict[str, Deque[float]] = defaultdict(
            lambda: deque(maxlen=window)
        )
        self._tokens: Dict[str, Deque[float]] = defaultdict(
            lambda: deque(maxlen=window)
        )
        self._tool_calls: Dict[str, Deque[float]] = defaultdict(
            lambda: deque(maxlen=window)
        )

    def observe(self, task_type: str, outcome: TaskOutcome) -> None:
        self._durations[task_type].append(float(outcome.duration_s))
        self._tokens[task_type].append(float(outcome.tokens))
        self._tool_calls[task_type].append(float(outcome.tool_call_count))

    def p90_duration(self, task_type: str) -> Optional[float]:
        return _percentile_90(list(self._durations.get(task_type, [])))

    def p90_tokens(self, task_type: str) -> Optional[float]:
        return _percentile_90(list(self._tokens.get(task_type, [])))

    def p90_tool_calls(self, task_type: str) -> Optional[float]:
        return _percentile_90(list(self._tool_calls.get(task_type, [])))


# --------------------------------------------------------------------------- #
# Near-miss sink
# --------------------------------------------------------------------------- #


class NearMissSink:
