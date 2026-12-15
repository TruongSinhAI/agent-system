quality/scoring.py

Composite quality scoring for agent tasks.

The raw success flag is binary: a task that needed four retries, thirty
tool calls and a user correction still reads `status=success`, so the
failure counter stays at 0 while the run was anything but clean. This
module replaces that flag with a 0-100 composite quality score derived
from six per-task signals, appends every score to
`metrics/quality_log.jsonl`, feeds the `QualityTrend` dashboard widget and
evaluates the near-miss alert rule after every task.

Signals
-------
a. latency     -- run latency against the p95 baseline for the task type;
                  at or under the baseline scores 1.0 and decays to 0 at
                  2.5x the baseline.
b. retry       -- retry_count; 0 retries scores 1.0 and decays to 0 at
                  RETRY_BUDGET retries.
c. tool_calls  -- tool_call_count against the per-type tool budget; inside
                  the budget scores 1.0 and decays to 0 at 2x the budget.
d. token_cost  -- token_cost against the per-type token budget; inside the
                  budget scores 1.0 and decays to 0 at 2x the budget.
e. verification-- verification_passed; a failed verification costs its whole
                  weight outright.
f. correction  -- user_correction_detected; a detected correction costs its
                  whole weight outright.

Aggregation
-----------
`quality = 100 * (0.30 * latency + 0.20 * retry + 0.10 * tool_calls
                  + 0.10 * token_cost + 0.20 * verification + 0.10 * correction)`

Latency and retry carry the largest weight because they are the two signals
the alert rule watches; verification is next because a failed check is a
real defect, and tool calls, token cost and corrections only size the waste.

Soft-failure layer
------------------
A second, lighter scoring layer runs alongside the success/failure counter
so that a run which "succeeded" but looks wrong is still counted. Every
task emits a 0-100 score built from five weighted signals:

a. retries_used   -- retry_count against RETRY_BUDGET, same decay as above.
b. latency        -- run latency against the p95 baseline for the task type.
c. token_cost     -- token_cost against the per-task-type median token cost
                     (TOKEN_MEDIAN), not the budget; 1.0 at or under the
                     median, decaying to 0 at 2x the median.
d. output_length  -- output length anomaly against the per-type median
                     output length; a run far longer or far shorter than
                     its peers loses score symmetrically.
e. consistency    -- self-consistency check on a 10% random sample of tasks
                     (CONSISTENCY_SAMPLE_RATE); a sampled task is re-run
                     and the agreement with the original output is scored,
                     unsampled tasks score 1.0 and pay no weight.

Scores are appended to `telemetry/scores.jsonl` as one JSON object per task
carrying the raw signals, the per-signal scores, the composite score, the
task type and the `soft_failure` flag. Any task scoring below
SOFT_FAILURE_THRESHOLD (60) is flagged `soft_failure=True` even when
`status=success`, and `score_distribution` is exposed in the daily summary
as the bucketed histogram plus the mean, p50, p95 and soft-failure rate.

Post-task scorer
----------------
`score_post_task` runs after the success flag has been set and reduces the
same run to a 1-5 grade from four weighted signals: verifier/assertion pass
rate on the output, retry or self-correction count, latency against the p50
for the task type, and token/cost against the p50 baseline. Each event is
appended to `telemetry/events.jsonl` as
`{task_id, task_type, success, quality_score, latency_ms, tokens, retries}`.

Reporting
---------
`sysctl quality-report --window 7d` prints, per task type, the mean quality,
the p50 and p95 latency, the cost per task, and flags any type whose mean
quality is below 3.5 or whose cost per task is more than 2x the baseline.
`sysctl quality-report --json` emits the same report as machine-readable
JSON.

Persistence
-----------
Every scored run is appended to `metrics/quality_log.jsonl` as one JSON
object carrying the raw signals, the per-signal scores, the composite score
and the task type, so the log is the single source for the widget and the
alert rule.

Dashboard
---------
`QualityTrend` renders a 7-day rolling sparkline per task type from that log
(`system quality --widget`), one line per task type, plus the trailing mean
and the current alert state.

Alert rule
----------
`check_alerts` compares the trailing 7-day window against the 7 days before
it and warns when p95 latency rises by more than 25% or when the mean
retry_count rises by more than 0.5, even while the success rate stays at
100%.

Score command
-------------
`sys score --window 7d` computes the five metrics the dashboard does not
track: (1) retry_count per task, (2) tokens and cost per task type,
(3) p50/p95 latency per task type, (4) the human-override rate and (5) the
duplicate-task rate (the same `prompt_hash` executed more than once inside
the window). It writes a Markdown report to `reports/quality_<date>.md`,
appends one row to `metrics/history.csv` and is called by the daily summary
so the task count is always accompanied by the cost and latency
distributions instead of a bare count.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --- configuration ---------------------------------------------------------

QUALITY_LOG_PATH = Path(
    os.environ.get("QUALITY_LOG", "metrics/quality_log.jsonl")
)
TELEMETRY_EVENTS_PATH = Path(
    os.environ.get("TELEMETRY_EVENTS", "telemetry/events.jsonl")
)
SCORES_LOG_PATH = Path(os.environ.get("QUALITY_SCORES", "telemetry/scores.jsonl"))
HISTORY_CSV_PATH = Path(os.environ.get("QUALITY_HISTORY", "metrics/history.csv"))
REPORTS_DIR = Path(os.environ.get("QUALITY_REPORTS", "reports"))

# Per-task-type budgets used by the tool-call and token-cost signals.
TOOL_BUDGET: dict[str, int] = {
    "default": 12,
    "research": 24,
    "coding": 30,
    "ops": 8,
    "chat": 4,
}

RETRY_BUDGET = 4

# Soft-failure layer: weighted signals, thresholds and sampling.
SOFT_FAILURE_THRESHOLD = 60.0
CONSISTENCY_SAMPLE_RATE = 0.10
OUTPUT_LENGTH_TOLERANCE = 1.75  # 1.0 at the median, 0 at 2x/0.5x the median.