```python
"""Multi-dimensional outcome scoring for task execution.

The legacy success signal was binary ("did the task return without an
exception?"), which produced a misleading 100% success rate across 291 tasks
while the knowledge base stayed empty.  A single boolean cannot distinguish
"a task that ran" from "a task that solved the problem" from "a task that
solved the problem inside budget", so this module replaces it with a
three-tier rubric recorded per task:

    executed   -- the task ran to completion without raising
    resolved   -- the stated objective was verifiably achieved, either by an
                  explicit acceptance-check function supplied by the caller or
                  by the registered output validators
    efficient  -- the task finished inside its budget for tokens, wall-clock
                  time and tool calls

All three tiers are persisted as separate columns in the ``outcomes`` table
and rolled up into the metrics

    success_rate_executed, success_rate_resolved, efficiency_score

A task that is executed but not resolved is a *silent failure*: it looks like
success to a boolean signal and like nothing at all to the knowledge base.
``OutcomeScorer.audit()`` therefore raises :class:`SilentFailureError` (or
emits an alert through the configured hook) when
``success_rate_executed == 1.0`` while ``success_rate_resolved < 0.85``.

Records are persisted to an ``outcomes`` table:

    outcomes(task_id, task_type, ts, latency_ms, cost, tokens, tool_calls,
             retries, executed, resolved, efficient, downstream_used,
             rubric_score)

plus auxiliary tables for per-task-type budgets and for the
downstream-consumption graph, which is needed to answer "did anything ever
read this output?".
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "OutcomeRecord",
    "OutcomeMetrics",
    "OutcomeScorer",
    "Budget",
    "Validator",
    "AcceptanceCheck",
    "SilentFailureError",
    "SOFT_FAILURE_WINDOW_S