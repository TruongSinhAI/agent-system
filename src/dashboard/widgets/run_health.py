"""Run Health dashboard widget + daily digest job.

The ``Run Health`` widget summarises how healthy a day of agent runs was:

* throughput        - tasks/day, with a 7-day sparkline
* correctness       - verified vs. raw success rate
* latency           - p50 / p95 task latency
* resilience        - retry rate
* economics         - cost per task
* workload mix      - top 5 task types by volume
* failure modes     - failure-class histogram
* KB growth         - entries added, entries retrieved, KB hit rate

``kb hit rate`` is defined as the percentage of tasks in which a KB entry was
both retrieved *and* used (cited/applied) before the task finished.

The digest job renders exactly the same markdown block as the widget and
appends it to ``reports/daily/YYYY-MM-DD.md`` so that trends stay queryable
over time (the block is delimited by HTML comments and replaced idempotently
when the job is re-run for the same day).

Usage
-----
    python -m src.dashboard.digest --daily
    python -m src.dashboard.digest --daily --date 2025-01-14 --dry-run
    python -m src.dashboard.digest --daily --json
    python -m src.dashboard.digest --daily --run-log data/runs.jsonl
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_RUN_LOG_GLOBS: Tuple[str, ...] = (
    "data/runs/*.jsonl",
    "data/runs.jsonl",
)
DEFAULT_REPORT_DIR = "reports/daily"
SPARKLINE_DAYS = 7
TOP_N_TASK_TYPES = 5
SPARKLINE_BARS = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
BEGIN_MARKER = "<!-- run-health:daily:begin -->"
END_MARKER = "<!-- run-health:daily:end -->"

SUCCESS_STATUSES =