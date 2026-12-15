"""Task-breakdown dashboard widget + `metrics report` data source.

Adds a `task_breakdown` widget to the ops dashboard, rendered from the task
result store, plus a non-interactive CLI path (`metrics report --window 7d
--format json`) that emits the *same* payload so it can be diffed day-over-day
and fed to alerting.

Panels
------
1. `success_rate`        -- success rate split by task_type and by verification
                            method, each with a 7-day sparkline.
2. `latency`             -- p50 / p95 / p99 latency per task_type.
3. `tokens_cost`         -- tokens + estimated cost per task_type, with
                            cost-per-verified-success.
4. `unverified_backlog`  -- counter + links to the oldest 10 unverified items.

Alerting thresholds (see `AlertThresholds`)
-------------------------------------------
* verified-success rate drops > 5%  (relative) vs the trailing 7-day mean
* p95 latency rises   > 40% (relative) vs the trailing 7-day mean
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Protocol, Sequence, Tuple

__all__ = [
    "TaskResult",
    "TaskResultStore",
    "InMemoryTaskResultStore",
    "AlertThresholds",
    "compute_metrics",
    "render_task_breakdown_widget",
    "build_report",
    "evaluate_alerts",
    "main",
]

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #

WIDGET_ID = "task_breakdown"
WIDGET_TITLE = "Task breakdown"
WIDGET_VERSION = 1

DEFAULT_WINDOW = "7d"
SPARKLINE_DAYS = 7

UNVERIFIED_BACKLOG_LINK_LIMIT = 10
TASK_DETAIL_URL = "/tasks/{task_id}"

VERIFICATION_METHODS: Tuple[str, ...] = ("auto", "human", "model_judge", "unverified")

# $ per 1M tokens, used when a result carries no explicit cost