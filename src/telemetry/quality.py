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

Near-miss quality scoring
-------------------------

A 100.0% success rate with zero failures is an uninformative signal, so every
task is additionally scored on four *soft-failure* axes by
:class:`NearMissSignal` and collapsed into a single composite
``quality_score`` in ``[0, 1]`` that is logged alongside the binary outcome:

    * ``latency_ratio``          - ``duration_ms`` divided by the p95 baseline
                                   for the task's *category*
                                   (:data:`NEAR_MISS_CATEGORY_BASELINES`),
                                   flagged when it exceeds 1.0
    * ``retry_count > 0``        - any retry at all is a soft failure
    * ``verification_score``     - 0-1 score from :class:`VerificationScorer`;
                                   flagged when it is < 0.8
    * ``human_correction``       - True when the user re-runs or edits the same
                                   ``task_id`` within
                                   ``HUMAN_CORRECTION_WINDOW_SECONDS`` (600s)

``quality_score`` is the weighted mean of the four axis scores with the
weights in :data:`NEAR_MISS_AXIS_WEIGHTS`; a task that succeeded on every axis
scores 1.0 and a task that tripped all four scores 0.0. :class:`NearMissLog`
persists these records to ``data/metrics/near_miss.jsonl`` and
:func:`near_misses_command` implements ``telemetry near-misses --window 7d``,
which ranks tasks by ``quality_score`` even though they "succeeded".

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
    "SelfScore