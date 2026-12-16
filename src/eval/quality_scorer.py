```python
"""quality.py — post-task quality scoring, persistence, and executor wiring.

Runs after every task completes and emits a record whose four axes are each
graded on a 0-10 scale:

  (a) completeness      — were all of the task's sub-requirements addressed
  (b) tool_efficiency   — tools called vs. the minimum needed
  (c) cost              — tokens + wall-clock vs. the task-class median
  (d) self_confidence   — the agent's own reported confidence, calibrated

``score_task(trace) -> QualityScore`` is the public entry point. Every score is
appended to ``data/quality_scores.jsonl``. ``attach_to_executor`` wires the
scorer into an executor so that each task emits exactly one score record
alongside its success flag.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: Every axis is graded on this scale.
AXIS_SCALE = 10.0

AXES: Sequence[str] = ("completeness", "tool_efficiency", "cost", "self_confidence")

DEFAULT_WEIGHTS: Dict[str, float] = {
    "completeness": 0.35,
    "tool_efficiency": 0.20,
    "cost": 0.20,
    "self_confidence": 0.25,
}

#: Median resource envelope per task class, used by axis (c).
TASK_CLASS_MEDIAN: Dict[str, Dict[str, float]] = {
    "default": {"tokens": 20_000.0, "wall_clock_s": 120.0},
    "code_edit": {"tokens": 30_000.0, "wall_clock_s": 180.0},
    "research": {"tokens": 45_000.0, "wall_clock_s": 300.0},
    "refactor": {"tokens": 60_000.0, "wall_clock_s": 420.0},
    "triage": {"tokens": 8_000.0, "wall_clock_s": 45.0},
}

DATA_DIR = Path(os.environ.get("QUALITY_DATA_DIR", "data"))
QUALITY_PATH = DATA_DIR / "quality_scores.jsonl"

SCHEMA_VERSION = 2


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class TaskTrace:
    """Everything the scorer needs from a finished task."""

    task_id: str
    task_type: str = "default"
    output: str = ""
    acceptance_criteria: Sequence[str] = field(default_factory=list)
    tools_called: int = 0
    minimum_tools: int = 1
    tokens: int = 0
    wall_clock_s: float = 0.0
    confidence: float = 0.5
    success: bool = True
    ts: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )


@dataclass
class QualityScore:
    """One graded task: four 0-10 axes plus a weighted overall grade."""

    task_id: str
    task_type: str
    ts: str
    axes: Dict[str, float]
    overall: float
    success: bool
    schema_version: int = SCHEMA_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


# ---------------------------------------------------------------------------
# Axis scorers (each returns 0-10)
# ---------------------------------------------------------------------------


def _clamp(value: float, low: float = 0.0, high: float = AXIS_SCALE) -> float:
    return max(low, min(high, value))


def score_completeness(output: str, criteria: Sequence[str]) -> float:
    """(a) Fraction of sub-requirements addressed, rescaled to 0-10.

    A criterion counts as addressed when a keyword probe derived from it is
    present in the output. An empty criteria set is not a free ten: it scores
    a neutral 5.0 because there is nothing to verify.
    """
    if not criteria:
        return 5.0
    haystack = output.lower()
    met = 0
    for criterion in criteria:
        probe = "".join(ch for ch in criterion.lower() if ch.isalnum() or ch == " ")
        words = [w for w in probe.split() if len(w) > 2]
        if not words:
            met += 1
            continue
        if any(w in haystack for w in words):
            met += 1
    return _clamp(AXIS_SCALE * met / len(criteria))


def score_tool_efficiency(tools_called: int, minimum_tools: int) -> float:
    """(b) 10 when tools called == minimum, decaying with the excess ratio."""
    minimum = max(1, int(minimum_tools))
    called = max(1, int(tools_called))
    ratio = called / minimum
    if ratio <= 1.0:
        return AXIS_SCALE
    return _clamp(AXIS_SCALE / ratio)


def score_cost(
    tokens: int,
    wall_clock_s: float,
    median: Mapping[str, float],
) ->