"""
metrics.py — per-task_type latency & token-cost tracking, reporting, dashboard, alerting.

Adds:
  * LatencyTokenTracker: records per-call latency + prompt/completion/total tokens,
    keyed by task_type, with rolling windows and a 30-day baseline.
  * `metrics report --window 7d` CLI: p50/p95/p99 latency, token cost, throughput,
    success rate per task_type.
  * render_dashboard(): side-by-side widget for throughput / success rate / latency
    percentiles.
  * Alerting: fires when a task_type's p95 exceeds 2x its 30-day baseline p95.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

WINDOW_SECONDS = {
    "1h": 3_600,
    "6h": 6 * 3_600,
    "24h": 24 * 3_600,
    "7d": 7 * 24 * 3_600,
    "30d": 30 * 24 * 3_600,
}

DEFAULT_REPORT_WINDOW = "7d"
BASELINE_WINDOW = "30d"
BASELINE_MULTIPLIER = 2.0          # alert when p95 > 2x baseline p95
MIN_BASELINE_SAMPLES = 20          # don't alert on a thin baseline
PRICE_PER_1K_TOKENS = 0.002        # USD, blended prompt+completion cost

# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Sample:
    """A single observed task execution."""

    ts: float
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    ok: bool
    task_type: str

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class TaskStats:
    """Aggregated stats for one task_type over one window."""

    task_type: str
    count: int = 0
    successes: int = 0
    failures: int = 0
    total_tokens: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_latency_ms: float = 0.0
    span_seconds: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0

    @property
    def success_rate(self) -> float:
        return (self.successes / self.count) if self.count else 0.0

    @property
    def mean_latency_ms(self) -> float:
        return (self.total_latency_ms / self.count) if self.count else 0.0

    @property
    def throughput_per_min(self) -> float:
        if self.span_seconds <= 0:
            return float(self.count)
        return (self.count / self.span_seconds) * 60.0

    @property
    def cost_usd(self) -> float:
        return (self.total_tokens / 1_000.0) * PRICE_PER_1K_TOKENS

    def as_dict(self) -> Dict[str, object]:
        return {
            "task_type": self.task_type,
            "count": self.count,
            "successes": self.successes,
            "failures": self.failures,
            "success_rate": round(self.success_rate, 4),
            "throughput_per_min": round(self.throughput_per_min, 3),
            "p50_ms": round(self.p50_ms, 2),
            "p95_ms": round(self.p95_ms, 2),
            "p99_ms": round(self.p99_ms, 2),
            "mean_latency_ms": round(self.mean_latency_ms, 2),
            "total_tokens": self.total_tokens,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost_usd, 6),
        }


@dataclass
class Alert:
    task_type: str
    p95_ms: float
    baseline_p95_ms: float
    ratio: float
    threshold_ms: float
    window: str = BASELINE_WINDOW

    def as_dict(self) -> Dict[str, object]:
        return {
            "task_type": self.task_type,
            "p95_ms": round(self.p95_ms, 2),
            "baseline_p95_ms": round(self.baseline_p95_ms, 2),
            "ratio": round(self.ratio, 3),
            "threshold_ms": round(self.threshold_ms, 2),
            "multiplier": BASELINE_MULTIPLIER,
            "window": self.window,
            "message": (
                f"{self.task_type}: p95 {self.p95_ms:.0f}ms exceeds "
                f"{BASELINE_MULTIPLIER:g}x 30-day baseline "
                f"({self.baseline_p95_ms:.0f}ms)"
            ),
        }

    def __str__(self) -> str:
        return self.as_dict()["message"]


# --------------------------------------------------------------------------- #
# Percentiles
# --------------------------------------------------------------------------- #


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile over a pre-sorted sequence."""
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    pos = (len(values) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(values[lo])
    return float(values[lo] + (values[hi] - values[lo]) * (pos - lo))


# --------------------------------------------------------------------------- #
# Tracker
# --------------------------------------------------------------------------- #


class LatencyTokenTracker:
    """Thread-safe-enough rolling tracker of latency and token cost per task_type."""

    def __init__(
        self,
        max_samples_per_type: int = 200_000,
        clock=time.time,
        price_per_1k_tokens: float = PRICE_PER_1K_TOKENS,
    ) -> None:
        self._samples: Dict[str, Deque[Sample]] = {}
        self._max = max_samples_per_type
        self._clock = clock
        self._price = price_per_1k_tokens

    # -- recording --------------------------------------------------------- #

    def record(
        self,
        task_type: str,
        latency_ms: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        ok: bool = True,
        ts: Optional[float] = None,
    ) -> Sample:
        sample = Sample(
            ts=ts if ts is not None else self._clock(),
            latency_ms=max(0.0, float(latency_ms)),
            prompt_tokens=max(0, int(prompt_tokens)),
            completion_tokens=max(0, int(completion_tokens)),
            ok=bool(ok),
            task_type=task_type,
        )
        bucket = self._samples.setdefault(task_type, deque(maxlen=self._max))
        bucket.append(sample)
        return sample

    def task_types(self) -> List[str]:
        return sorted(self._samples)

    # -- windowing --------------------------------------------------------- #

    def window_samples(self, task_type: str, window: str) -> List[Sample]:
        cutoff = self._clock() - WINDOW_SECONDS[window]
        return [s for s in self._samples.get(task_type, ()) if s.ts >= cutoff]

    def stats(self, task_type: str, window: str = DEFAULT_REPORT_WINDOW) -> TaskStats:
        return self._stats_for(task_type, self.window_samples(task_type, window))

    def report(self, window: str = DEFAULT_REPORT_WINDOW)