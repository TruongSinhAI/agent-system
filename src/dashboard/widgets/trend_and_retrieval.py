```python
"""
dashboard_widget.py

Dashboard widget module for the task-quality analytics surface.

Three panels, one payload:

  1. throughput_latency  -- 14-day volume sparkline + p50/p95 latency by task
                            category, with anomaly highlighting when a category's
                            volume or latency shifts > 2 sigma from its own baseline.
  2. quality_distribution -- histogram of composite quality scores plus the
                            week-over-week delta.
  3. kb_retrieval_impact -- per-task KB retrieval flag / entry ID and the
                            composite quality score with vs. without retrieval,
                            rendered as a lift percentage.

Served by:  GET /api/dashboard/summary

The module is framework-agnostic at its core (pure functions over a data source
abstraction) and ships with a FastAPI router. If FastAPI is not installed, the
router factory is skipped and the core can be consumed directly or wired into
Flask/Django/ASGI by hand.

Usage:
    from dashboard_widget import build_summary, make_router

    app = FastAPI()
    app.include_router(make_router(my_task_source))
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_WINDOW_DAYS = 14
DEFAULT_SIGMA_THRESHOLD = 2.0
DEFAULT_HISTOGRAM_BINS = 10
DEFAULT_SCORE_RANGE = (0.0, 100.0)
MIN_BASELINE_POINTS = 3          # days required before a z-score is meaningful
SPARKLINE_BUCKETS = 14           # one sparkline point per day

# --------------------------------------------------------------------------- #
# Domain records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskRecord:
    """One task execution as observed by the pipeline.

    `quality_score` is the composite quality score *with* whatever retrieval
    occurred. `quality_score_without_kb` is the counterfactual composite score
    produced by the shadow/ablation scorer; when absent, retrieval lift is
    reported as unavailable for that task