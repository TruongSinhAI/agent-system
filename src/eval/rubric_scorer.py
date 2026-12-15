"""Quality / scoring layer for agent tasks.

The existing pipeline only records a binary success flag per task.  This module
adds a graded quality layer on top of that flag.

Public API
----------
``score_task(task, output) -> {"score": 0-100, "dimensions": {...}}``

Dimensions evaluated (each 0-100, higher is better):

1. ``goal_completeness``   - how much of the task's goal / checklist was satisfied
2. ``output_specificity``  - concreteness of the produced output (artifacts,
   numbers, paths, code, no hedging filler)
3. ``efficiency``          - steps / tokens consumed relative to a *learned*
   baseline for that task class
4. ``self_correction``     - retry / self-correction count penalty
5. ``user_dissatisfaction``- a user follow-up or revision within 10 minutes of
   completion (proxy for silent dissatisfaction)

Records are appended to ``metrics/quality_scores.jsonl``.

CLI
---
    python quality.py score --task task.json --output out.json
    python quality.py report --window 7d
    python quality.py baseline --window 30d

``quality report --window 7d`` prints p10/p50/p90 of the overall quality score
and flags every task class whose median score is below the threshold (default 70).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA_VERSION = 1
DEFAULT_METRICS_DIR = os.path.join("metrics")
QUALITY_FILE = "quality_scores.jsonl"
BASELINE_FILE = "quality_baselines.json"
LOW_MEDIAN_THRESHOLD = 70.0
FOLLOWUP_WINDOW_MINUTES = 10.0

# Weights sum to 1.0.  Dimensions that are unknown (None) have their weight
# redistributed proportionally over the dimensions that *are* known.
DEFAULT_WEIGHTS: Dict[str, float] = {
    "goal_completeness": 0.35,
