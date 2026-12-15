"""quality/scoring.py

Near-miss quality scoring for agent tasks.

The raw success flag is binary: a task that needed four retries and two tool
errors still reads `status=success`, so the failure counter stays at 0 while the
run was anything but clean. This module runs after every task and derives a
0-100 near-miss score from four weighted signals, appends every score to
`metrics/quality.jsonl`, and queues anything below the soft-failure threshold
to `metrics/soft_failures.jsonl` for analysis.

Signals
-------
a. retry   -- retry count plus tool-error count, scored even when the task
              ultimately succeeded; 0 retries/errors scores 1.0, the signal
              decays toward 0 across RETRY_BUDGET events.
b. steps   -- steps taken versus the median step count for that prompt
              signature; inside [0.5x, 2x] of the median scores 1.0, outside
              the band the score decays toward 0.
c. output  -- output length deviation from the signature median length plus
              schema conformance; length inside [0.2x, 5x] scores 1.0 and a
              schema mismatch costs its half of the signal outright.
d. latency -- empirical percentile of the run's latency inside the signature
              baseline; at or under LATENCY_OK percentile scores 1.0, above it
              the score decays to 0 at the 100th percentile.

Aggregation
-----------
`quality = 100 * (0.30 * retry + 0.25 * steps + 0.25 * output + 0.20 * latency)`

Retries carry the largest weight because they are the only signal that sees a
near miss directly; steps, output and latency only localise it.

Soft failures
-------------
Any score below SOFT_FAIL_BELOW (70) is appended to the soft-failure queue with
its weakest signals named, so runs that were rescued by retries still reach
analysis even though the failure counter reads 0.

Reporting
---------
`quality_report(window, below)` returns count, mean, min, max, p10/p50/p90, the
band counts and the sub-threshold tail for a trailing window, and the same data
is exposed by `system quality --last 7d --below 70`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --- configuration ---------------------------------------------------------

QUALITY_PATH = Path(os.environ.get