```python
#!/usr/bin/env python3
"""Per-task quality scoring, persistence and reporting.

Goes beyond binary success/failure by producing a continuous quality score
for every task execution:

    score = w1 * schema_valid            (output passes the task's schema)
          + w2 * inverted(retries)       (fewer retries / rework rounds = better)
          + w3 * inverted(latency)       (duration vs. p95 for that task type)
          + w4 * inverted(human_edits)   (fewer post-hoc human fixes = better)

Every component is normalised to [0, 1]; missing measurements are treated as
neutral and their weight is redistributed across the observed components.

Scores are persisted to ``metrics/quality_history.db`` and a one-line daily
summary is emitted.  Reporting is available through::

    metrics quality --days 7

which prints the score distribution and flags the worst-performing 10 task
types.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DB_PATH = Path(os.environ.get("QUALITY_DB_PATH", "metrics/quality_history.db"))
DAILY_SUMMARY_PATH = Path(
    os.environ.get("QUALITY_DAILY_SUMMARY_PATH", "metrics/quality_daily.log")
)

DEFAULT_WEIGHTS: Dict[str, float] = {
    "schema_valid": 0.35,   # w1 - output valid against the task schema
    "rework": 0.25,         # w2 - retries / rework rounds (inverted)
    "latency": 0.20,        # w3 - duration vs p95 for the task type (inverted)
    "human_edits": 0.20,    # w4 - human edits after the task (inverted)
}

# Saturation points for the inverted components.  A value at (or beyond) the
# cap scores 0.0; a value