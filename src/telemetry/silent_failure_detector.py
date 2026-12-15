```python
#!/usr/bin/env python3
"""
near-miss scoring module
=======================

Flags tasks that were *reported* as successful but exhibit anomaly signals
("silent failures" / "near misses"):

  (a) output schema validation failures that were auto-repaired
  (b) retry counts > 1
  (c) latency > 2x the p95 latency for that task type
  (d) token / output-length truncation
  (e) empty or degenerate outputs (0 bytes, repeated n-grams)

Each task gets a `near_miss_score` in [0, 1] which is emitted into the run log,
plus a new `metrics.silent_failure_rate` aggregate field.

Silent-failure detector
-----------------------

In addition to the statistical near-miss scorer above, this module ships a
*deterministic* invariant checker that runs **after every task completes**.
Each task type declares a set of invariants; the detector scores the finished
output against them:

  * non-empty output
  * expected schema keys present
  * expected file paths created on disk
  * no truncation markers ("...", "[truncated]", "<cut>", ...)
  * no hedging / give-up phrasing ("I could not ...", "I wasn't able to ...")
  * numeric sanity bounds (token counts, byte sizes, exit codes, ...)

When one or more invariants break, a `soft_failure` event is emitted carrying a
`confidence` score in [0, 1]. Soft failures are surfaced **separately** from
hard failures in the metrics feed so that a task can be "green" (not hard
failed) while still being reported as suspect.

CLI:
    analyze telemetry near-misses --window 7d --threshold 0.6
    status --report soft-failures --since 24h

The module is dependency-free (stdlib only) and can be used as a library:

    from near_miss import score_telemetry, detect_soft_failure
    report = score_telemetry(records, window="7d", threshold=0.6)
    event  = detect_soft_failure(record, task_type="build")
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "Signal",
    "NearMissAssessment",
    "score_record",
    "score_telemetry",
    "silent_failure_rate",
    "SIGNAL_WEIGHTS",
    # ---- silent-failure detector ----
    "Invariant",
    "InvariantViolation",
    "SoftFailureEvent",
    "TASK_INVARIANTS",
    "DEFAULT_INVARIANTS",
    "TRUNCATION_MARKERS",
    "HEDGE_PHRASES",
    "SOFT_FAILURE_WEIGHTS",
    "check_invariants",
    "detect_soft_failure",
    "on_task_complete",
    "soft_failure_rate",
    "split_failures",
]


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

#: Base weight of each signal before severity scaling.
SIGNAL_WEIGHTS: Dict[str, float] = {
    "schema_auto_repair": 0.22,   # (a)
    "retry_storm":        0.18,   # (b)
    "latency_outlier":    0.20,   # (c)
    "truncation":         0.20,   # (d)
    "degenerate_output":  0.20,   # (e)
}

LATENCY_P95_MULTIPLIER = 2.0     # "latency > 2x p95" for that task type
NEAR_MISS_DEFAULT_THRESHOLD = 0.6

# ---- silent-failure detector configuration --------------------------------- #

#: Confidence contributed by each broken invariant class.
SOFT_FAILURE_WEIGHTS: Dict[str, float] = {
    "non_empty":       0.35,
    "schema_keys":     0.30,
    "file_paths":      0.25,
    "no_truncation":   0.30,
    "no_hedge":        0.25,
    "numeric_bounds":  0.20,
}

#: Substrings that indicate the output was cut short.
TRUNCATION_MARKERS: Tuple[str, ...] = (
    "...",
    "[truncated]",
    "[...]",
    "<cut>",
    "<truncated>",
    "truncated",
    "…",
)

#: Phrases that indicate the model gave up or hedged instead of doing the work.
HEDGE_PHRASES: Tuple[str, ...] = (
    "i could not",
