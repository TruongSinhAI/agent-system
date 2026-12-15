"""System health: surface metric-integrity warnings instead of raw success rates.

Raw success rates are trivially gameable: a run that never exercises a
verification gate, or one that only ever replays trivial tasks, reports 100%
while proving very little.  This module computes *integrity* signals and
exposes them through two surfaces:

  * CLI  -- ``system health`` (subcommand of the ``system`` CLI group), with
    ``check`` and ``widget`` actions plus a ``--json`` payload.
  * UI   -- :func:`render_health_widget`, the dashboard panel body.

Integrity signals implemented:

  SATURATED_METRIC  alert   success_rate == 100% for > 50 consecutive tasks
  EMPTY_KB          alert   knowledge_entries == 0 and tasks > 20
  UNVERIFIED_RATIO  gauge   share of tasks lacking any verification gate
  COVERAGE          stat    % of distinct task_types exercised in the last 7 days
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "Task",
    "HealthSnapshot",
    "HealthAlert",
    "Gauge",
    "HealthReport",
    "SATURATED_RUN_LIMIT",
    "EMPTY_KB_TASK_LIMIT",
    "COVERAGE_WINDOW_DAYS",
    "build_report",
    "render_health_widget",
    "cmd_health",
    "register",
    "main",
]

# --------------------------------------------------------------------------
# Thresholds
# --------------------------------------------------------------------------

#: A streak strictly longer than this with zero failures means the metric is
#: saturated (nothing is failing, so the number carries no information).
SATURATED_RUN_LIMIT = 50

#: With more tasks than this and an empty knowledge base, "success" is hollow.
EMPTY_KB_TASK_LIMIT = 20

#: Rolling window used by the coverage statistic.
COVERAGE_WINDOW_DAYS = 7

#: Gauge bands for UNVERIFIED_RATIO (upper bound, band name), evaluated in order.
UNVERIFIED_BANDS: Tuple[Tuple[float, str],