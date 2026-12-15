"""Quality trend widget + regression detection for the task dashboard.

This module provides:

* :class:`QualityTrendWidget` -- a 7-day rolling, per-task-domain view of
  success rate, p95 latency, tokens/task, retry rate and verification pass
  rate, rendered as unicode sparklines.
* :class:`RegressionDetector` -- raises a :class:`DashboardAlert` when any
  tracked metric worsens by more than 20% week-over-week, or when a single
  domain's success rate falls below the 95% floor (even if the global rate is
  100%).
* :class:`QualityTrendDashboardWidget` -- the ``quality-trend`` widget. It
  renders three panels over a rolling 30-day window:

  1. a stacked area chart of :class:`OutcomeGrade` distribution (full grade
     histogram, not merely success/fail),
  2. p50/p95 latency and token cost broken down per task type,
  3. the knowledge base growth curve with a retrieval-hit-rate overlay.

  The same widget can be exported as JSON for external alerting via
  :meth:`QualityTrendDashboardWidget.to_dict` /
  :meth:`QualityTrendDashboardWidget.export_json` (default target
  ``dashboard/data/quality_trend.json``).
* :func:`register_quality_trend` / :data:`QUALITY_TREND_REGISTRY_ENTRY` --
  hooks used by ``src/dashboard/layout.py`` to add the widget to the
  dashboard registry. ``QUALITY_TREND_REGISTRY_ENTRY`` also declares the CLI
  surface ``dashboard --widget quality-trend``.

The module is dependency free (stdlib only) so it can be imported by the
dashboard renderer without pulling in extra packages.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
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
    "METRIC