"""Outcome-quality scorer: a lightweight 0-1 score that complements pass/fail.

The binary success flag answers "did the task finish?".  It says nothing about
whether the result was any good.  :class:`OutcomeScorer` produces a 0-1 quality
score from three cheap signals:

    verifier  - rule/verifier checks run against the produced output
    judge     - a 1-5 LLM-as-judge rubric call, made on a sampled 10% of tasks
    retry     - post-hoc retry/undo signals: did the user re-run, edit, or
                revert the outcome within 10 minutes?

The judge is the only signal that costs anything, so it is sampled; when it is
skipped its weight is redistributed across the remaining signals.  Every scored
task is appended to ``metrics/outcomes.jsonl`` and trailing-window aggregation
is available through :meth:`OutcomeScorer.aggregate`.

The dashboard reads :meth:`OutcomeScorer.dashboard_headline`, whose headline
metric is the *quality-adjusted success rate* rather than the raw success rate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_OUTCOME_PATH = Path(os.environ.get("OUTCOME_METRICS_PATH", "metrics/outcomes.jsonl"))
DEFAULT_WINDOW = "7d"

DASHBOARD_HEADLINE = "Quality-adjusted success rate"
SUCCESS_RATE_HEADLINE = "Success rate"  # kept only for the migration note

# Composite weights.  Weights are renormalised over the signals that fired.
SIGNAL_WEIGHTS: Dict[str, float] = {
    "verifier": 0.45,
    "judge": 0.35,
    "retry": 0.20,
}

# Verifier/rule checks.  Each satisfied check contributes its weight, capped at 1.0.
VERIFIER_CHECKS: Dict[str, float]