```python
"""quality_metrics.py

Derived quality signals that supplement the binary success rate.

The binary "did the task succeed?" metric is necessary but insufficient: a
system can report a perfect success rate while quietly retrying everything
three times, silently repairing invalid outputs, or drifting in latency.  This
module computes four *derived* signals, buckets them per day, and persists
them in ``metrics.db`` so they can be trended alongside success rate:

1. ``retry_rate``              - share of tasks that required >1 execution attempt.
2. ``self_correction_rate``    - share of tasks where an internal validation step
                                 failed and was repaired before final output.
3. ``latency_p50`` / ``latency_p95`` - wall-clock latency percentiles per
                                 ``task_type``.
4. ``first_pass_quality_score`` - a 0-1 LLM-as-judge rubric score evaluated on a
                                 random 10% sample of completed tasks.

All four are exposed through the CLI::

    metrics quality --days 7

which also prints one daily summary line per day::

    Tasks: 243 | Success: 100% | Retry: x% | Self-corrected: y% | Quality(p10 sample): z

The module is intentionally dependency-free (stdlib only) and degrades
gracefully: if the judge backend is unreachable the score is computed by a
documented heuristic fallback and flagged as such rather than aborting the run.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sqlite3
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = os.environ.get("METRICS_DB", "metrics.db")
DEFAULT_SAMPLE_FRACTION = 0.10
MIN_SAMPLE_SIZE = 1  # never sample less than one task when >=1 task exists
QUALITY_RUBRIC_VERSION = "llm-judge-rubric-v1"
JUDGE_MAX_TOKENS = 256
JUDGE_TIMEOUT