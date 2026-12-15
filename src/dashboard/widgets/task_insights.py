"""Weekly task-insights digest.

This module renders the same five panels shown by the dashboard's
``TaskInsightsWidget`` and mirrors them into a weekly digest that can be
delivered as an email and/or a Slack post.

Panels
------
1. Task volume sparkline over the selected period with a 7-day moving average.
2. Verification coverage % and quality_score distribution histogram.
3. Task-type breakdown from intent clustering, with success rate per type and
   low-volume types highlighted.
4. KB growth curve with new/updated/hit entries for the period plus the top-5
   most-reused entries.
5. Latency and token-cost percentiles (p50/p95/p99) per task type.

The digest command accepts ``--period 7d|30d|90d`` and is wired into the
scheduler as the ``weekly_digest`` cron entry (see ``src/core/scheduler.py``).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import smtplib
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

try:  # pragma: no cover - stdlib always present, kept for safety
    from urllib import request as urlrequest
except ImportError:  # pragma: no cover
    urlrequest = None

LOG = logging.getLogger(__name__)

__all__ = [
    "DigestPeriod",
    "TaskInsightsDigest",
    "Panel",
    "build_digest",
    "render_markdown",
    "render_html",
    "render_text",
    "weekly_digest_job",
    "main",
    "CRON_JOB_NAME",
]

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

CRON_JOB_NAME = "weekly_digest"

PANEL_TASK_VOLUME = "task_volume"
PANEL_VERIFICATION = "verification"
PANEL_TASK_TYPES = "task_types"
PANEL_KB_GROWTH = "kb_growth"
PANEL_COST = "cost"

ALL_PANELS: Sequence[str] = (
    PANEL_TASK_VOLUME,
    PANEL_VERIFICATION,
    PANEL_TASK_TYPES