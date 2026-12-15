"""Automation-opportunity detection and the `ops report` daily digest CLI.

The :class:`AutomationOpportunityDetector` is designed to be invoked hourly
(e.g. from a cron entry or the agent scheduler).  It scans the trailing
``LOOKBACK_DAYS`` of task logs, groups them by execution signature, and emits
:class:`AutomationOpportunity` records for clusters that clear both the volume
and the sequence-stability bars.

The ``ops report --daily`` command renders a one-page digest covering verified
vs. raw success rate, p50/p95 latency and cost, near-miss signatures, KB growth
and the top automation opportunities ranked by estimated monthly savings.

Usage::

    ops report --daily
    ops report --daily --notify slack --window-days 7
    ops report --detect --json

"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

LOOKBACK_DAYS: int = 7
MIN_OCCURRENCES_PER_WEEK: int = 20
MIN_SEQUENCE_STABILITY: float = 0.85
NEAR_MISS_MIN_OCCURRENCES: int = 12
NEAR_MISS_MIN_STABILITY: float = 0.60
CACHE_TTL_HOURS: int = 24
WORK_DAYS_PER_MONTH: float = 21.75
DETECTOR_INTERVAL_HOURS: int = 1

RECOMMEND_DETERMINISTIC_TOOL = "collapse into deterministic tool"
RECOMMEND_CRON_AGENT = "promote to scheduled cron agent"
RECOMMEND_CACHE = "cache result for {n} hours"
RECOMMEND_HUMAN = "needs human judgment — do not automate"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaskLog:
    """A single task execution as recorded by the observability pipeline."""

    task_id: str
    started_at: datetime
    duration_ms: float
    tokens: int
    cost_usd: float
    tool_sequence: Tuple[str, ...]
    raw_success: bool
    verified_success: Optional[bool]