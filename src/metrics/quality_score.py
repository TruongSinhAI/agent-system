"""Multi-dimensional task outcome scoring for the agent harness.

Adds four sub-scores per task alongside the existing binary ``success`` flag:

    completeness      did every stated sub-requirement get an addressed output block?
    verification      was the result checked by an independent mechanism?
    efficiency        tokens / latency / tool-calls vs. rolling median for task_class
    revision_count    how many times the task was re-run or edited afterwards

Sub-scores are persisted to the metrics table and surfaced through:

    metrics report --window 7d
    Dashboard > Outcome Quality  (4 sparklines over 14d + cost/successful-task trend)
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

REVISION_PENALTY_RERUN = 0.30
REVISION_PENALTY_EDIT = 0.15

# Independent verification mechanisms, most -> least convincing.
VERIFICATION_STRENGTH = {
    "test_run": 1.00,
    "schema_validation": 0.90,
    "re_read": 0.75,
    "lint": 0.70,
    "type_check": 0.85,
    "diff_review": 0.60,
}

# Phrases that indicate the agent asserted success without checking.
SELF_ASSERTION_PATTERNS = (
    r"\bshould (?:now )?work\b",
    r"\bthis (?:will|should) (?:pass|succeed)\b