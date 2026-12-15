"""Multi-dimensional task scoring and daily quality reporting.

This module replaces the previous binary (pass/fail) notion of task success with
a multi-axis telemetry layer. Success rate is saturated at 100% and therefore
carries no signal, so every task execution records the following axes:

    * ``latency_ms``                 - wall clock duration of the task
    * ``tokens_in`` / ``tokens_out`` - input and output tokens consumed
    * ``cost_usd``                   - billed cost for the task
    * ``retry_count``                - number of retries performed
    * ``tool_call_count``            - total tool invocations (fatal or not)
    * ``self_critique_score``        - 0-10 score from a lightweight judge rubric
                                      (completeness, relevance, formatting)
    * ``user_correction``            - True when the same ``task_id`` is re-run
                                      within ``USER_CORRECTION_WINDOW_SECONDS``

Call :func:`record` at the end of every task to append one JSON line to
``data/metrics/daily.jsonl``, and serve :func:`health_quality_payload` from
``GET /health/quality`` to expose 7-day p50/p95 latency, cost per task and
retry rate per task type.

On top of that rubric layer this module carries a *quality telemetry* layer
(:class:`TaskSignal`, :class:`QualityTelemetry`, :class:`DailyRollup`) that
records the non-binary per-task signals ``duration_ms``, ``token_in`` /
``token_out``, ``tool_call_count``, ``retry_count`` and a ``self_score`` in
``[0, 1]`` produced by a cheap heuristic (:class:`SelfScoreHeuristic`: output
length versus expected length, schema validity and an empty-output check).
Signals are rolled up per day into ``metrics/daily.jsonl`` together with p50 /
p95 latency, mean ``self_score`` and ``success_rate``.

:func:`health_widget` (``--widget health``) renders a 7-day sparkline of
``success_rate`` alongside p95 latency and mean ``self_score``, and flags any
day where ``success_rate`` is 100% but p95 latency or mean ``self_score``
degrades by more than 20% against the trailing 7-day mean.

Near-miss telemetry
-------------------

``success`` is a binary flag that hides almost everything interesting: a task
that succeeded on its fourth retry, after three tool errors, in twice the usual
latency and with half the expected output is indistinguishable from a clean
run. :class:`NearMissTelemetry` therefore records, per task:

    * ``retry_count``            - retries performed before the terminal attempt
    * ``tool_error_count``       - tool invocations that returned an error
    * ``duration_ms``            - wall clock duration of the task
    * ``p95_baseline_ms``        - the p95 latency baseline in force at the time
    * ``output_validation_score``- 0-1 score from :class:`OutputValidator`
                                   (cheap schema / heuristic checker)
    * ``degraded``               - True when ``success`` is True but any axis is
                                   poor

A task is *degraded* when it succeeded yet retries >=
``NEAR_MISS_RETRY_THRESHOLD``, or tool errors >=
``NEAR_MISS_TOOL_ERROR_THRESHOLD``, or ``duration_ms`` exceeds
``NEAR_MISS_LATENCY_FACTOR`` times the p95 baseline, or
``output_validation_score`` < ``NEAR_MISS_VALIDATION_THRESHOLD``.

``metrics report --window 7d`` prints the success rate, the degraded rate,
p50/p95 latency and the top-5 degraded task types over the requested window.

Only the standard library is used.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "RubricWeights",
    "RubricScores",
    "LightweightJudge",
    "TaskMetrics",
    "TaskRecord",
    "QualityAggregator",
    "TelemetryCollector",
    "record",
    "write_daily_report",
    "health_quality_payload",
    "percentile",
    "SILENT_FAILURE_TOOL_ERROR_THRESHOLD",
    "SILENT_FAILURE_QUALITY_THRESHOLD",
    "USER_CORRECTION_WINDOW_SECONDS",
    "DAILY_METRICS_PATH",
    "HEALTH_WINDOW_DAYS",
    "SelfScoreHeuristic",
    "TaskSignal",
    "DailyRollup",
    "QualityTelemetry",
    "OutputValidator",
    "NearMissRecord",
    "NearMissTelemetry",
    "DegradedTaskType",
    "NEAR_MISS_RETRY_THRESHOLD",
    "NEAR_MISS_TOOL_ERROR_THRESHOLD",
    "NEAR_MISS_LATENCY_FACTOR",
    "NEAR_MISS_VALIDATION_THRESHOLD",
    "NEAR_MISS_P95_BASELINE_MS",
    "metrics_report",
]

# --------------------------------------------------------------------------
# thresholds and paths
# --------------------------------------------------------------------------

SILENT_FAILURE_TOOL_ERROR_THRESHOLD = 3
SILENT_FAILURE_QUALITY_THRESHOLD = 0.45
USER_CORRECTION_WINDOW_SECONDS = 900
HEALTH_WINDOW_DAYS = 7

DAILY_METRICS_PATH = Path(
    os.environ.get("KB_METRICS_PATH", "data/metrics/daily.jsonl")
)
NEAR_MISS_PATH = Path(
    os.environ.get("KB_NEAR_MISS_PATH", "data/metrics/near_miss.jsonl")
)

NEAR_MISS_RETRY_THRESHOLD = 1
NEAR_MISS_TOOL_ERROR_THRESHOLD = 1
NEAR_MISS_LATENCY_FACTOR = 1.5
NEAR_MISS_VALIDATION_THRESHOLD = 0.6
NEAR_MISS_P95_BASELINE_MS = float(
    os.environ.get("KB_NEAR_MISS_P95_MS", "4000")
)

_SPARK = "▁▂▃▄▅▆▇█"


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _day_key(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).date().isoformat()


def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile; ``0.0`` for an empty sample."""
    clean = sorted(float(v) for v in values)
    if not clean:
        return 0.0
    if len