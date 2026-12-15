```python
"""Quality trend widget + regression detection for the task dashboard.

This module provides:

* :class:`QualityTrendWidget` -- a 7-day rolling, per-task-domain view of
  success rate, p95 latency, tokens/task, retry rate and verification pass
  rate, rendered as unicode sparklines.
* :class:`RegressionDetector` -- raises a :class:`DashboardAlert` when any
  tracked metric worsens by more than 20% week-over-week, or when a single
  domain's success rate falls below the 95% floor (even if the global rate is
  100%).
* :func:`register_quality_trend` / :data:`QUALITY_TREND_REGISTRY_ENTRY` --
  hooks used by ``src/dashboard/layout.py`` to add the widget to the
  dashboard registry.

The module is dependency free (stdlib only) so it can be imported by the
dashboard renderer without pulling in extra packages.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import (
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    MutableMapping,
    Optional,
    Sequence,
    Tuple,
)

__all__ = [
    "Metric",
    "METRIC_DIRECTION",
    "DomainDailyMetrics",
    "DomainWindow",
    "MetricDelta",
    "DashboardAlert",
    "Severity",
    "RegressionDetector",
    "QualityTrendWidget",
    "QUALITY_TREND_REGISTRY_ENTRY",
    "register_quality_trend",
]


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


class Metric(str, Enum):
    """Metrics tracked by the quality trend widget."""

    SUCCESS_RATE = "success_rate"
    P95_LATENCY = "p95_latency"
    TOKENS_PER_TASK = "tokens_per_task"
    RETRY_RATE = "retry_rate"
    VERIFICATION_PASS_RATE = "verification_pass_rate"


#: Whether a higher value is better ("up") or worse ("down") for each metric.
METRIC_DIRECTION: Mapping[Metric, str] = {
    Metric.SUCCESS