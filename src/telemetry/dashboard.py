"""dashboard.py — operational metrics widget + JSON endpoint.

Replaces the previous success-rate-only view with:

  * p50 / p95 / p99 task duration
  * tokens-per-task and cost-per-task trends over 7 and 30 days
  * retry count distribution
  * tool-call fan-out per task type
  * top-10 task types by volume and by cost
  * knowledge coverage ratio (tasks matched to an active playbook / total tasks)
  * a saturation flag that greys out success-rate when it has been 100% for 7+ days

Added by the metrics-widget change — four dimensions the previous report omitted:

  (a) latency percentiles p50 / p95 / p99 per task_type, each with a 7-day
      sparkline of its p95 so a regression is visible per task type;
  (b) cost per task — tokens *and* API calls — plus daily burn;
  (c) retry / repair count per task, because a task that succeeds on attempt 3
      is not equivalent to one that succeeds on attempt 1;
  (d) task-volume anomaly band — z-score of today's task count against the
      trailing 30-day mean, alerting when |z| > 2.5.

Output is a JSON block plus a compact table; `--html` also writes
reports/dashboard.html.

Usage:
    dashboard --metrics                 # render the widget to stdout
    dashboard --metrics --window 30     # 30-day window
    dashboard --metrics --html          # also write reports/dashboard.html
    dashboard --serve-metrics --port 8080   # GET /metrics
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

WINDOWS = (7, 30)
TOP_N = 10
SATURATION_THRESHOLD_DAYS = 7
SATURATION_SUCCESS_RATE = 1.0
SPARKLINE_DAYS = 7
AN