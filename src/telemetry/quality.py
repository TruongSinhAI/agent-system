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
