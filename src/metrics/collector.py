"""Task execution with outcome-quality instrumentation.

A run is only interesting if we know *how good* the result was.  Merely
not raising is a very weak signal: a handler can return ``None``, an empty
string, or hallucinated prose and still look like a "success" to a bare
``try/except``.

This module therefore separates two questions:

1. *Did the task raise?*  -> ``TaskStatus.FAILED``
2. *Was the result any good?* -> ``verification_score`` in ``[0.0, 1.0]``

A task that completes without error but scores below ``DEGRADED_THRESHOLD``
(0.6) is reported as ``TaskStatus.DEGRADED`` rather than silently counted as a
win.

Verification is pluggable: pass any objects satisfying the :class:`Verifier`
protocol (``name`` attribute + ``verify(task, result)`` method) as
``TaskRunner(verifiers=[...])``.  Three ready-made verifiers are provided:

* :class:`SchemaVerifier`    - structural/type validation of the payload
* :class:`OutputLengthVerifier` - emptiness and length bounds
* :class:`LLMJudgeVerifier`  - rubric scoring for freeform text

On top of that binary/graded outcome, :class:`MetricsCollector` keeps the
per-task economics and shape of every run -- ``duration_ms``,
``input_tokens``, ``output_tokens``, ``cost_usd``, ``retry_count``,
``tool_call_count`` and ``task_type`` -- so latency can be summarised as
p50/p95/p99 per task type and plotted as a task_type x day heatmap.

The heatmap is shipped as the ``dashboard/widgets/perf_matrix.html`` widget
(:data:`PERF_MATRIX_WIDGET` template + :func:`render_perf_matrix_widget`).
Alongside the heatmap it carries a *silent degradation* panel: a task type
whose p95 latency has risen more than 30% over its 7-day rolling median is
flagged even when its success rate is still 100%, because "nothing failed"
and "nothing got slower" are different claims.

Latent-failure signals
----------------------

A 100% success rate hides as much as it reveals.  Every outcome therefore also
carries the signals that say *how* the win was achieved:

* ``retry_count``     - how many attempts it took before something returned
* ``fallback_used``   - whether the degraded path (backup handler/model) ran
* ``partial_result``  - whether the payload is incomplete but was shipped anyway
* ``latency_p50/p95/p99`` - per task type, via :func:`percentile`
* ``near_miss``       - a success that needed a retry, a fallback, or shipped
  partial output

:attr:`TaskMetrics.near_miss` is the single boolean that folds those together,
and :meth:`MetricsCollector.daily_summary` reports the pair as
``clean successes: X / messy successes: Y`` so a flat success curve can still
show the work degrading underneath it.
"""

from __future__ import annotations

import html
import math
import time
from dataclasses import dataclass, field
from enum import Enum
from statistics import median
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

__all__ = [
    "TaskStatus",
    "TaskOutcome",
    "VerificationReport",
    "Verifier",
    "SchemaVerifier",
    "OutputLengthVerifier",
    "LLMJudgeVerifier",
    "TaskRunner",
    "DEGRADED_THRESHOLD",
    "TaskMetrics",
    "MetricsCollector",
    "percentile",
    "rolling_median",
    "SILENT_DEGRADATION_THRESHOLD",
    "SILENT_DEGRADATION_WINDOW",
    "PERF_MATRIX_WIDGET",
    "render_perf_matrix_widget",
]

#: A task that finishes without raising but scores below this is `degraded`.
DEGRADED_THRESHOLD = 0.6

#: Relative p95 increase (over the 7-day rolling median) that counts as a
#: *silent* degradation -- i.e. latency got worse while success