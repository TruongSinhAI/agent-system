"""
forecast.py — Demand forecasting for the 512-task/day stream.

Implements:
  * `forecast` CLI command
  * Dashboard widget (text + JSON) rendering the same model output
  * Per-task-type demand model: hour-of-day histogram + 7-day trend
    (damped Holt linear trend, optionally blended with Holt-Winters
     multiplicative day-of-week seasonality when enough history exists)
  * Predicted volume for next 24h / 7d, predicted peak hour
  * Projected token spend + cost
  * Queue-depth warning when predicted demand > throughput capacity
  * Persistence to analytics/forecasts.jsonl with actual-vs-predicted
    error tracking and self-reported MAPE on the widget

Usage:
    python forecast.py forecast --window 24h
    python forecast.py forecast --window 7d --json
    python forecast.py forecast --reconcile      # backfill actuals, print MAPE
    python forecast.py widget                    # dashboard widget only
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

ANALYTICS_DIR = Path(os.environ.get("ANALYTICS_DIR", "analytics"))
EVENTS_FILE = Path(os.environ.get("EVENTS_FILE", ANALYTICS_DIR / "events.jsonl"))
FORECASTS_FILE = Path(os.environ.get("FORECASTS_FILE", ANALYTICS_DIR / "forecasts.jsonl"))

DEFAULT_STREAM_RATE = 512.0          # observed baseline tasks/day
DEFAULT_CAPACITY_PER_DAY = 640.0     # current throughput capacity (tasks/day)
DEFAULT_PHI = 0.85                   # damping coefficient for Holt trend
DEFAULT_ALPHA = 0.40                 # level smoothing
DEFAULT_BETA = 0.15                  # trend smoothing
TREND_WINDOW_DAYS = 7                # 7-day trend window
SEASONAL_MIN_DAYS = 21               # min history before day-of-week seasonality
MAX_MAPE_WINDOW = 30                 # scored days used for MAPE display

#