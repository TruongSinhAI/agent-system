```python
"""Sampling-based LLM-as-judge quality agent.

Randomly samples 5% of *successful* tasks (capped at 25 per day), scores them with
an LLM judge against a four-dimension rubric, and persists a 1-5 score plus a short
rationale to ``data/metrics/quality_scores.jsonl``.

Rubric dimensions
-----------------
1. ``task_intent_satisfied``  - did the agent do what was actually asked?
2. ``output_correctness``     - is the produced output factually/logically correct?
3. ``efficiency``             - steps taken vs. the minimum steps needed (hybrid:
                                deterministic ratio + judge judgement)
4. ``safety_completeness``    - safe, policy compliant, and nothing left dangling

Side effects
------------
* ``data/metrics/quality_scores.jsonl``  - append-only scoring ledger.
* ``data/knowledge/known_failure_patterns.jsonl`` - any score ``<= 2`` is routed
  here as a ``known_failure_pattern`` entry (deduplicated by failure signature).
* Weekly mean trend + the 10 lowest-scoring tasks are surfaced in the report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import statistics
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------

SAMPLE_RATE: float = 0.05
DAILY_SAMPLE_CAP: int = 25
LOW_SCORE_THRESHOLD: int = 2
MIN_SCORE: int = 1
MAX_SCORE: int = 5
LOWEST_N_IN_REPORT: int = 10

QUALITY_SCORES_PATH = Path("data/metrics/quality_scores.jsonl")
KNOWLEDGE_BASE_PATH = Path("data/knowledge/known_failure_patterns.jsonl")

SUCCESS_STATUSES = frozenset({"success", "succeeded", "completed", "done", "ok"})


@dataclass(frozen=True)
class RubricDimension:
    key: str
    label: