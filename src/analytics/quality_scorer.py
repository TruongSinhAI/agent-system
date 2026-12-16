```python
#!/usr/bin/env python3
"""Task runner with multi-dimensional quality scoring.

Replaces the binary success/fail metric with a `QualityReport` composed of four
sub-scores, each normalized to a 0-100 scale:

  1. efficiency        1 - (tokens_used / median_tokens_for_task_class)
  2. step_economy      1 - ((retries + redundant_tool_calls) / total_steps)
  3. completeness      rubric checklist derived from the task type
  4. self_consistency  agreement between the verifier verdict and verdicts
                       produced by re-running it against temperature-shifted
                       prompts

Reports are persisted to `data/quality_scores.parquet` and surfaced as a
`quality` field alongside the legacy `success` field in the daily report.

A second, near-miss layer sits on top of that report. Failure rate is 0%, so the
binary metric carries no learning signal; `score_task(task, result)` instead
produces a 0-100 quality score per task from six observable signals:

  latency_z, token_z, retry_count, output_len_ratio, tool_call_count,
  self_report_confidence

Every scored task is appended to `analytics/quality.jsonl`. Any task scoring
below 40, or whose latency exceeds 2x the median latency for its task class, is
flagged as a `soft_failure` even when it returned success.

CLI:
    task_runner.py run --task-id ... --score-quality
    task_runner.py report [--date 2024-01-01]
    task_runner.py medians
    task_runner.py sysctl quality --last 7d --worst 20
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

DATA_DIR = Path(os.environ.get("TASK_RUNNER_DATA_DIR", "data"))
QUALITY_SCORES_PATH = DATA_DIR / "quality_scores.parquet"
REPORTS_DIR = DATA_DIR / "reports"

ANALYTICS_DIR = Path(os.environ.get("TASK_RUNNER_ANALYTICS_DIR", "analytics"))
QUALITY_JSONL_PATH = ANALYTICS_DIR / "quality.jsonl"

# --------------------------------------------------------------------------- #
# Task classes / medians
# --------------------------------------------------------------------------- #

TASK_CLASS_UNKNOWN = "general"

# Fallback medians (tokens) used when the persisted history does not yet hold
# enough samples for a task class. Overridden at runtime by observed history.
DEFAULT_MEDIAN_TOKENS: Dict[str, float] = {
    "general": 4000.0,
    "code_generation": 9000.0,
    "refactor": 7000.0,
    "research": 12000.0,
    "data_analysis": 10000.0,
    "ops": 3000.0,
}

# --------------------------------------------------------------------------- #
# Near-miss / quality scoring layer
# --------------------------------------------------------------------------- #

# A task is a 'soft failure' when its quality score falls below this threshold
# or when its latency exceeds SOFT_FAILURE_LATENCY_MULTIPLIER x the median
# latency observed for its task class -- regardless of the success flag.
SOFT_FAILURE_SCORE_THRESHOLD = 40.0
SOFT_FAILURE_LATENCY_MULTIPLIER = 2.0

# Minimum samples per task class before an observed median is trusted.
MIN_SAMPLES_FOR_MEDIAN = 5

# Weights for the six signals. They sum to 1.0.
SIGNAL_WEIGHTS: Dict[str, float] = {
    "latency_z": 0.25,
    "token_z": 0.20,
    "retry_count": 0.20,
    "output_len_ratio": 0.10,
    "tool_call_count": 0.10,
    "self_report_confidence": 0.15,
}

# Latency/tokens above which a z-score is clamped, so a single outlier cannot
# pin the score at zero.
Z_CLAMP = 4.0


@dataclass
class TaskResult:
    """Raw observables captured for a single task execution."""

    success: bool
    latency_s: float
    tokens_used: int
    retry_count: int = 0
    output_len: int = 0
    tool_call_count: int = 0
    self_report_confidence: float = 0.0
    expected_output_len: Optional[int] = None
    task_class: str = TASK_CLASS_UNKNOWN
    task_id: str = ""
    started_at: str = ""


@dataclass
class QualityScore:
    """The 0-100 near-miss score plus the raw signals that produced it."""

    task_id: str
    task_class: str
    latency_z: float
    token_z: float
    retry_count: int
    output_len_ratio: float
    tool_call_count: int
    self_report_confidence: float
    score: float
    soft_failure: bool
    reasons: List[str] = field(default_factory=list)
    success: bool = True
    scored_at: str = ""


def _median_or_default(values: Sequence[float], fallback: float) -> float:
    if len(values) >= MIN_SAMPLES_FOR_MEDIAN:
        return float(statistics.median(values))
    return float(fallback)


def _z_score(value: float, median: float, spread: float) -> float:
    """Robust z-score against the median, clamped to +/- Z_CLAMP."""
    if spread <= 0:
        return 0.0
    return max(-Z_CLAMP, min(Z_CLAMP, (value - median) / spread))


def _signal_score(z: float, invert: bool = False) -> float:
    """Map a clamped z-score onto 0-100. Lower-is-better by default."""
    magnitude = min(abs(z), Z_CLAMP) / Z_CLAMP
    if invert:
        magnitude = 1.0 - magnitude
    return magnitude * 100.0


def score_task(task: Mapping[str, Any], result: TaskResult) -> Dict[str, Any]:
    """Score one task execution on the near-miss layer.

    Returns a dict with the six raw signals, the composite 0-100 `score`, and
    the `soft_failure` flag with human-readable `reasons`.
    """
    task_class = result.task_class or str(task.get("task_class", TASK_CLASS_UNKNOWN))
    task_id = result.task_id or str(task.get("task_id", ""))

    history = load_quality_records()
    class_latencies = [r["latency_s"] for r in history if r.get("task_class") == task