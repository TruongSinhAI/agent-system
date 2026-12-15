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

CLI:
    analyze telemetry near-misses --window 7d --threshold 0.6

The module is dependency-free (stdlib only) and can be used as a library:

    from near_miss import score_telemetry
    report = score_telemetry(records, window="7d", threshold=0.6)
"""

from __future__ import annotations

import argparse
import json
import math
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

LATENCY_P95_MULTIPLIER = 2.0     # "latency > 2x p9