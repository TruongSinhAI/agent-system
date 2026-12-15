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

The same signals back a leading-indicator dashboard widget
(``metrics dashboard``) which tracks the things that degrade *before* failures
do:

* p50 / p95 task duration vs. a 7-day rolling baseline
* retry rate per ``task_class``
* tool-level error rate
* token / cost per successful task
* verification pass rate
* knowledge-citation rate
* a "near-miss" list of tasks that succeeded but exceeded 2x the median
  duration for their class, or required >= 1 retry

Snapshots are persisted to ``metrics/history.parquet`` (with a JSONL fallback
when pandas/pyarrow are unavailable) and a daily digest is emitted listing the
top 3 anomalies ranked by deviation from the rolling baseline.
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
   