"""Leading-indicator metrics for agent/automation tasks.

Pass/fail rate is a lagging indicator: by the time a task fails outright, the
degradation has usually been visible for days in slower responses, silent
retries, fallback paths and rising cost.  ``LeadingIndicatorCollector`` records
per-task signals that are *independent* of pass/fail:

* wall-clock duration (p50 / p95)
* tool-call count
* retry count
* fallback-path usage
* token / cost consumed
* output length

They are exposed through:

* ``metrics report --window 7d`` CLI command
* a three-panel dashboard widget (``render_dashboard`` / ``dashboard_panels``)

Alerts fire when p95 duration or cost per successful task rises more than 25%
over the prior, equally sized window.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

__all__ = [
    "TaskMetrics",
    "TaskMetricsStore",
    "JsonlTaskMetricsStore",
    "InMemoryTaskMetricsStore",
    "LeadingIndicatorCollector",
    "TaskTypeMetrics",
    "MetricsReport",
    "Alert",
    "parse_window",
    "percentile",
    "build_report",
    "dashboard_panels",
    "render_dashboard",
    "main",
]

DEFAULT_ALERT_THRESHOLD = 0.25
DEFAULT_WINDOW = "7d"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_PARTIAL = "partial"

_WINDOW_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([mhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 6