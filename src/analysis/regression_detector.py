```python
"""Nightly regression / drift detection for task-quality and efficiency metrics.

Entry point (nightly cron)::

    python -m src.analysis.regression_detector --window 7

What it does
------------
1. Loads the daily metrics table (one row per day, wide format).
2. Computes rolling 7-day means / standard deviations for every tracked
   metric: quality sub-scores, p50/p95 latency, tokens-per-task and
   tool-call-count-per-task.
3. Flags point anomalies with |z| > 2.5 measured against the *trailing*
   30-day baseline (the 30 days strictly preceding the evaluation day, so
   the observation under test never contaminates its own baseline).
4. Runs a two-sided Mann-Kendall trend test (with tie correction and a
   Theil-Sen slope) over the same trailing 30-day baseline to catch slow
   drift that never trips a hard z-score threshold.
5. Writes ``reports/regressions_YYYY-MM-DD.json``.
6. Renders the ``drift_watch`` dashboard widget: one sparkline per metric
   with flagged inflection points marked.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

try:  # pragma: no cover - optional dependency
    from scipy import stats as _scipy_stats
except Exception:  # pragma: no cover
    _scipy_stats = None

try:  # pragma: no cover - optional dependency
    from src.dashboard import DashboardWidget
except Exception:  # pragma: no cover
    DashboardWidget = None  # type: ignore[assignment]


LOG = logging.getLogger("analysis.regression_detector")

# --------------------------------------------------------------------------------------
# Configuration defaults
# --------------------------------------------------------------------------------------

DEFAULT_WINDOW = 7
DEFAULT_BASELINE_WINDOW = 30
DEFAULT_Z_THRESHOLD = 2.5
DEFAULT_ALPHA = 0.05
DEFAULT_REPORT_DIR = Path("reports")
DEFAULT_DATA_GLOBS = (
    "data/metrics_daily.parquet",
    "