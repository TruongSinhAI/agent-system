quality_metrics.py — A quality metrics module that goes beyond binary success/failure.

Tracks per task: wall-clock latency (p50/p95), token/cost consumption, retry count,
human-override/edit distance, and resolution_depth (steps taken vs. minimum plausible steps).
Exposes `metrics report --window 7d` and `metrics baseline` subcommands.
Surfaces the three worst outliers per day (slowest, most expensive, most retries)
in the daily summary.

Success-quality instrumentation: '100% success / 0 failures' is a suspiciously flat
signal, so every task also records duration_ms, retry_count, token_cost,
tool_call_count, and a boolean `clean_success` (succeeded with 0 retries and under
the p90 duration for that task_type). `metrics quality --window 24h` returns
clean_success_rate, p50/p90/p99 duration, and cost-per-task per task_type.
Records are appended to metrics/quality.jsonl and `--dashboard` prints an ASCII
sparkline of the last 14 days.

Quality/cost dimension: success rate is saturated at 100% and no longer
discriminates, so each task now also records latency_ms, tokens_in, tokens_out,
tool_calls, retries, and a heuristic `quality_score` in [0, 1] derived from
empty-output, truncation, retry count, and a user re-ask within 60s.
`metrics report --window 24h` prints p50/p95 latency, cost per task, and the
10 lowest quality_score tasks. Every report persists a snapshot to
`metrics/daily/<date>.json`.

Non-binary outcome telemetry: 'success' is only pass/fail, so 100% success is
uninformative. Every task now also records duration_ms, tokens_in/tokens_out,
cost_usd, retry_count, human_edits_after (diff count against the emitted output),
and a 1-5 self_critique_score. `metrics report --window 7d` surfaces p50/p95
latency, cost per task, and a `silent_failure` flag for tasks that succeeded but
were edited or retried.

Quality dimension (latency / cost / retries / first-attempt): binary success does
not capture how expensive or how painful a task was. Every task now also records
duration_ms, a token/cost estimate (token_cost), retry_count, and a
`first_attempt_ok` flag (succeeded with retry_count == 0). Exposed via
`src/cli/report.py quality --last 7d`, which returns p50/p95 latency, median
retries, and cost-per-task, and raises a regression alert when p95 latency rises
more than 25% week-over-week.
"""

import argparse
import json
import math
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

QUALITY_STORE = Path("metrics/quality.jsonl")
DAILY_DIR = Path("metrics/daily")
SPARKLINE_CHARS = " .:-=+*#%@"
DASHBOARD_DAYS = 14

# Quality/cost dimension
RE_ASK_WINDOW_SECONDS = 60
LOWEST_QUALITY_SHOWN = 10
USD_PER_1K_TOKENS = 0.002
QUALITY_WEIGHTS = {
    "empty_output": 0.35,
    "truncated": 0.25,
    "retries": 0.20,
    "re_ask": 0.20,
}
RETRY_PENALTY_CAP = 3  # retries at/above this fully consume the retry weight

# Non-binary outcome telemetry
SELF_CRITIQUE_MIN = 1
SELF_CRITIQUE_MAX = 5
DEFAULT_REPORT_WINDOW = "7d"

# Quality dimension (latency / cost / retries / first-attempt)
QUALITY_CLI_PATH = "src/cli/report.py"
QUALITY_WINDOW_DAYS = 7
P95_REGRESSION_THRESHOLD = 0.25  # alert when p95 rises >25% week-over-week
TOKENS_PER_1K = 1000
FIRST_ATTEMPT_LABEL = "first_attempt_ok"


# ---------------------------------------------------------------------------
# Per-task metric record
# ---------------------------------------------------------------------------

@dataclass
class TaskMetrics:
    """Quality metrics for a single task execution."""
    task_id: str
    timestamp: datetime
    success: bool

    # Wall-clock latency
    latency_ms: float = 0.0

    # Token / cost consumption
    tokens_used: int = 0
    cost_usd: float = 0.0

    # Retry behavior
    retry_count: int = 0

    # Human override / edit distance
    human_override: bool = False
    edit_distance: int = 0  # Levenshtein or similar distance if output was modified

    # Resolution depth: steps taken vs. minimum plausible steps
    steps_taken: int = 0
    min_plausible_steps: int = 1  # floor to avoid division by zero

    # Success-quality instrumentation
    task_type: str = "default"
    duration_ms: float = 0.0
    token_cost: float = 0.0
    tool_call_count: int = 0
    clean_success: bool = False

    # Quality/cost dimension
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    retries: int = 0
    output_chars: int = 0
    truncated: bool = False
    empty_output: bool = False
    re_ask_within_60s: bool = False

    # Non-binary outcome telemetry
    human_edits_after: int = 0
    self_critique_score: Optional[int] = None  # 1-5, None when not self-critiqued

    # Quality dimension (latency / cost / retries / first-attempt)
    first_attempt_ok: bool = True
    cost_estimate_usd: float = 0.0

    @property
    def resolution_depth(self) -> float:
        """Score: how many extra steps beyond the minimum plausible path."""
        return self.steps_taken / max(self.min_plausible_steps, 1)

    @property
    def was_modified(self) -> bool:
        return self.human_override or self.edit_distance > 0

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def effective_retries(self) -> int:
        return max(self.retries, self.retry_count)

    @property
    def edited_after_success(self) -> bool:
        """True when a human touched the emitted output after the fact."""
        return self.human_edits_after > 0 or self.human_override

    @property
    def silent_failure(self) -> bool:
        """Succeeded, but was edited or retried — pass/fail hides this."""
        return self.success and (self.edited_after_success or self.effective_retries > 0)

    @property
    def observed_duration_ms(self) -> float:
        """Latency, preferring the explicit duration_ms instrumentation."""
        return self.duration_ms if self.duration_ms > 0 else self.latency_ms

    @property
    def observed_cost_usd(self) -> float:
        """Cost estimate, falling back to the token-derived figure."""
        if self.cost_estimate_usd > 0:
            return self