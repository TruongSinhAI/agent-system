"""metrics.py — success-rate metrics with Wilson score intervals and a sample-size guard.

Replaces the raw "success rate: 100.0%" readout with a point estimate plus a
95% Wilson score confidence interval, and annotates it with a confidence label
derived from the sample size so that tiny samples are never read as certainty.

Usage:
    python metrics.py                     # daily report
    python metrics.py --trend 30d         # daily report + 30-day sparklines
    python metrics.py --history other.jsonl --trend 7d
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import date, datetime, timedelta

DEFAULT_HISTORY = os.path.join("metrics", "history.jsonl")
Z_DEFAULT = 1.96  # 95% two-sided normal quantile

SPARK = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"  # 8 levels, index 0 = blank

# --------------------------------------------------------------------------
# core statistics
# --------------------------------------------------------------------------


def success_rate_with_ci(successes: int, n: int, z: float = Z_DEFAULT):
    """Wilson score interval for a binomial proportion.

    Returns ``(point_estimate, lower, upper)`` as fractions in [0, 1].
    ``n == 0`` yields ``(0.0, 0.0, 0.0)`` rather than raising, so callers can
    print a degenerate line instead of crashing.
    """
    n = int(n)
    successes = int(successes)
    if n <= 0:
        return (0.0, 0.0, 0.0)
    successes = max(0, min(successes, n))
    p = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    centre = p + z2 / (2.0 * n)
    margin = z * math.sqrt(p * (1.0 - p) / n + z2 / (4.0 * n * n))
    lower = max(0.0, (centre - margin) / denom)
