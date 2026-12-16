"""quality.py — 0-1 quality scoring for completed tasks.

Three cheap signals, each graded on a 0-1 scale, are combined into a single
quality score for every finished task:

  (a) output validity   — the output is non-empty and satisfies the task's
                          declared schema (if one was declared)
  (b) tool efficiency   — tools called vs. the task-type median; anything
                          above 2x the median is flagged as an outlier
  (c) self-critique     — a critic pass in which the model rates its own
                          output 1-5 against the original instruction

Scores are persisted to ``metrics/quality.jsonl`` (one JSON object per line)
and are surfaced by the task runner behind the ``--with-quality`` flag.

A score below ``SOFT_FAILURE_THRESHOLD`` (0.6) is a *soft failure*: it is
routed into the same retry/learning path as a hard failure, so a task that
"worked" but scored poorly still gets retried and still contributes to the
learning log.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

#: Quality is always reported on a 0-1 scale.
SCORE_MIN = 0.0
SCORE_MAX = 1.0

AXES: Sequence[str] = ("output_validity", "tool_efficiency", "self_critique")

DEFAULT_WEIGHTS: Dict[str, float] = {
    "output_validity": 0.35,
    "tool_efficiency": 0.30,
    "self_critique": 0.35,
}

#: Median tool-call count per task type, used by signal (b).
MEDIAN_TOOL_CALLS: Dict[str, float] = {
    "default": 3.0,
    "code_edit": 4.0,
    "research": 6.0,
    "refactor": 8.0,
    "triage": 2.0,
}

#: Tools called above this multiple of the median are flagged as outliers.
OUTLIER_MULTIPLIER = 2.0

#: Self-critique is rated 1-5; both ends are mapped onto the 0-1 scale.
CRITIQUE_MIN_RATING = 1
CRITIQUE_MAX_RATING = 5

#: Below this score a task is a soft failure and joins the retry/learning path.
SOFT_FAILURE_THRESHOLD = 0.6

METRICS_DIR = Path(os.environ.get("QUALITY_METRICS_DIR", "metrics"))
QUALITY_PATH = METRICS_DIR / "quality.jsonl"

SCHEMA_VERSION = 3


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class TaskTrace:
    """Everything the scorer needs from a finished task."""

    task_id: str
    instruction: str = ""
    task_type: str = "default"
    output: str = ""
    schema: Optional[Mapping[str, Any]] = None
    tools_called: int = 0
    tokens: int = 0
    wall_clock_s: float = 0.0
    success: bool = True
    ts: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )


@dataclass
class QualityScore:
    """One graded task: three 0-1 axes plus a weighted overall grade."""

    task_id: str
    task_type: str
    ts: str
    axes: Dict[str, float]
    overall: float
    success: bool
    tool_outlier: bool = False
    soft_failure: bool = False
    critique_rating: Optional[int] = None
    schema_version: int = SCHEMA_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


# ---------------------------------------------------------------------------
# Signal scorers (each returns 0-1)
# ---------------------------------------------------------------------------


def _clamp(value: float, low: float = SCORE_MIN, high: float = SCORE_MAX) -> float:
    return max(low, min(high, value))


def _schema_valid(output: str, schema: Optional[Mapping[str, Any]]) -> bool:
    """Lightweight structural check against a declared schema.

    Only the shapes we actually emit are validated: ``{"type": "object"}``
    requires a JSON object, ``{"type": "array"}`` requires a JSON array, and a
    ``{"required": [...]}`` schema requires every named key to be present in
    the parsed payload. Anything unparseable against a schema is invalid.
    """
    if schema is None:
        return True
    expected = schema.get("type")
    try:
        payload = json.loads(output)
    except (TypeError, ValueError):
        return expected is None