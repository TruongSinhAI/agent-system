```python
"""Daily digest widget and `report digest` CLI command.

Renders a single markdown summary that covers:

1. Task volume vs the 7-day and 30-day rolling averages (with delta arrows).
2. Outcome distribution from the :class:`TaskOutcome` enum, including retry
   and silent-failure counts.
3. p50/p95 latency plus the three slowest task types.
4. Per-task-type success rates, sorted ascending so the weakest category
   surfaces first.
5. Knowledge base growth and the top recurring signatures.
6. An ``anomalies`` section that fires when volume drops > 40%, p95 latency
   rises > 50%, or any task type's success rate falls below 90%.

Each digest is persisted to ``reports/digests/YYYY-MM-DD.md`` so consecutive
runs can be diffed for trend analysis.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DIGEST_DIR = Path("reports") / "digests"

VOLUME_DROP_THRESHOLD = 0.40          # fire when volume falls > 40%
LATENCY_RISE_THRESHOLD = 0.50         # fire when p95 rises > 50%
SUCCESS_RATE_FLOOR = 0.90             # fire when any task type < 90%
SLOWEST_TASK_TYPES = 3
TOP_SIGNATURES = 5
ARROW_DEADBAND = 0.02                 # +/- 2% counts as "flat"


class TaskOutcome(str, Enum):
    """Canonical outcome of a single task execution."""

    SUCCESS = "success"
    FAILED = "failed"
    RETRIED = "retried"
    SILENT_FAILURE = "silent_failure"
    TIMEOUT = "timeout"
    SKIPPED = "skipped"

    @classmethod
    def coerce(cls, value: Any) -> "TaskOutcome":
        if isinstance(value, cls