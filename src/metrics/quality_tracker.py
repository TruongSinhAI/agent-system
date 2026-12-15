"""
quality_metrics.py — A quality metrics module that goes beyond binary success/failure.

Tracks per task: wall-clock latency (p50/p95), token/cost consumption, retry count,
human-override/edit distance, and resolution_depth (steps taken vs. minimum plausible steps).
Exposes `metrics report --window 7d` and `metrics baseline` subcommands.
Surfaces the three worst outliers per day (slowest, most expensive, most retries)
in the daily summary.
"""

import argparse
import json
import math
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple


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

    @property
    def resolution_depth(self) -> float:
        """Score: how many extra steps beyond the minimum plausible path."""
        return self.steps_taken / max(self.min_plausible_steps, 1)

    @property
    def was_modified(self) -> bool:
        return self.human_override or self.edit_distance > 0

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["timestamp"] = self.timestamp.isoformat()
        d["resolution_depth"] = self.resolution_depth
        d["was_modified"] = self.was_modified
        return d


# ---------------------------------------------------------------------------
# Aggregation helpers
# ---------------------------------------------------------------------------

def percentile(values