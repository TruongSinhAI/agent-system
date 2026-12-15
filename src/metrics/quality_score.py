"""Multi-dimensional task outcome scoring for the agent harness.

Adds four sub-scores per task alongside the existing binary ``success`` flag:

    completeness      did every stated sub-requirement get an addressed output block?
    verification      was the result checked by an independent mechanism?
    efficiency        tokens / latency / tool-calls vs. rolling median for task_class
    revision_count    how many times the task was re-run or edited afterwards

Sub-scores are persisted to the metrics table and surfaced through:

    metrics report --window 7d
    Dashboard > Outcome Quality  (4 sparklines over 14d + cost/successful-task trend)

The binary ``success`` flag is additionally superseded by a five-axis quality
scorer (:func:`score_task`) which returns a normalized :class:`QualityScore`:

    outcome_validity        did the output pass a schema / assertion check?
    efficiency              tokens and wall-clock vs. the playbook baseline from the KB
    retries                 self-corrections before success (normalized, 1.0 == none)
    first_pass_resolution   did it succeed without human escalation?
    cost_ratio              actual cost / expected cost

    composite = 0.4*outcome + 0.2*efficiency + 0.2*first_pass
              + 0.1*(1 - retries) + 0.1*cost_ratio

Every score is appended to ``metrics/quality_history.parquet`` and the daily
report surfaces ``mean_quality_7d`` and ``quality_p10``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 2

# --------------------------------------------------------------------------- #
# Weights
# --------------------------------------------------------------------------- #

COMPOSITE_WEIGHTS = {
    "completeness": 0.35,
    "verification": 0.25,
    "efficiency": 0.15,
    "revision": 0.25,
}

EFFICIENCY_WEIGHTS = {"tokens": 0.40, "latency": 0.35, "tool_calls": 0.25}

REVISION_P