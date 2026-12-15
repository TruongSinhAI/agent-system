```python
"""Post-task quality scoring layer.

Runs after every successful task, emits a 0-100 score plus a dimension
breakdown, persists scores to `.data/quality_scores.jsonl`, and exposes a
`--quality-report` CLI flag that prints p50/p90 scores, per-task-type
averages, and a 7-day trend.

Public surface:
    QualityScorer.score(task, result, rubric=None) -> ScoreRecord
    QualityScorer.record(score)                   -> None
    QualityScorer.report(days=7)                  -> dict
    DEFAULT_RUBRICS                               -> dict[str, Rubric]
    register_rubric(task_type, rubric)            -> None
    main(argv)                                    -> int
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_STORE_PATH = Path(os.environ.get("QUALITY_STORE", ".data/quality_scores.jsonl"))
SCHEMA_VERSION = 1

# Dimension weights must sum to 1.0 per rubric; enforced at construction.
KNOWN_DIMENSIONS = (
    "correctness",
    "completeness",
    "format_conformance",
    "tool_efficiency",
    "self_reported_confidence",
)


# --------------------------------------------------------------------------
# Rubric model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DimensionWeight:
    name: str
    weight: float
    # Optional callable(result, task) -> float in [0, 1]. When None, the scorer
    # falls back to a generic heuristic for that dimension.
    heuristic: Optional[Callable[[Mapping[str, Any], Mapping[str, Any]], float]] = None


@dataclass(frozen=True)
class Rubric:
    task_type: str
    weights: Sequence[DimensionWeight]
    # Multiplier applied to the raw weighted score, e.g. to penalise
    # over-long tool chains. Clamped to [0, 1].
    penalty: float = 1.0
    notes: str = ""

    def __post_init__(self) -> None:
        total = sum(w.weight for w in self.weights)
        if not math.isclose(total, 1.0, rel_tol=1e-6, abs_tol=1e-9):
            raise ValueError(
                f"rubric {self.task_type!r} weights sum to {total}, expected 1.0"
            )
        names = [w.name for w in self.weights]
        unknown = [n for n in names if n not in KNOWN_DIMENSIONS]
        if unknown:
            raise ValueError(f"rubric {self.task_type!r} has unknown dimensions: {unknown}")
        if not 0.0 <= self.penalty <= 1.0:
            raise ValueError("rubric penalty must be within [0, 1]")

    def weight_map(self) -> Dict[str, float]:
        return {w.name: w.weight for w in self.weights}

    def heuristic_for(self, dimension: str) -> Optional[Callable[[Mapping[str, Any], Mapping[str, Any]], float]]:
        for w in self.weights:
            if w.name == dimension:
                return w.heuristic
        return None


# --------------------------------------------------------------------------
# Built-in heuristics
# --------------------------------------------------------------------------


def _clamp01(x: float) -> float:
    if x != x:  # NaN
        return 0.0
    return max(0.0, min(1.0, x))


def _text_of(result: Mapping[str, Any]) -> str:
    out = result.get("output")
    if isinstance(out, str):
        return out
    if isinstance(out, Mapping):
        return json.dumps(out, sort_keys=True)
    return str(out or "")


def _h_correctness(result: Mapping[str, Any], task: Mapping[str, Any]) -> float:
    """Prefers an explicit verifier verdict; otherwise infers from exit status."""
    verdict = result.get("verdict")
    if isinstance(verdict, Mapping):
        passed = verdict.get("passed")
        total = verdict.get("total") or 0
        if isinstance(passed, bool):
            return 1.0 if passed else 0.0
        if total:
            return _clamp01(float(passed) / float(total))
    if result.get("exit_code") in (0, None):
        return 1.0
    return 0.25


def _h_completeness(result: Mapping[str, Any], task: Mapping[str, Any]) -> float:
    required = task.get("required_outputs") or []
    if not required:
        return 1.0 if _text_of(result).strip() else 0.0
    produced = result.get("outputs") or {}
    hits = 0
    for key in required:
        if key in produced and produced[key] not in (None, "", []):
            hits += 1
        elif key in _text_of(result):
            hits += 1
    return _clamp01(hits / float(len(required)))


def _h_format(result: Mapping[str, Any], task: Mapping[str, Any]) -> float:
    spec = (task.get("format") or {}).get("required") or []
    if not spec:
        return 1.0
    text = _text_of(result)
    hits = sum(1 for token in spec if token in text)
    return _clamp01(hits / float(len(spec)))


def _h_tool_efficiency(result: Mapping[str, Any], task: Mapping[str, Any]) -> float:
    budget = task.get("tool_budget") or result.get("tool_budget")
    used = result.get("tool_calls")
    if not isinstance(used, int) or used <= 0:
        return 1.0
    if not isinstance(budget, int) or budget <= 0:
        return 0.7
    return _clamp01(budget / float(used))


def _h_confidence(result: Mapping[str, Any], task: Mapping[str, Any]) -> float:
    conf = result.get("confidence")
    if isinstance(conf, (int, float)):
        return _clamp01(float(conf))
    if isinstance(conf, str):
        try:
            return _clamp01(float(conf))
        except ValueError:
            return 0.5
    return 0.5


# --------------------------------------------------------------------------
# Default rubrics per task type
# --------------------------------------------------------------------------

DEFAULT_RUBRICS: Dict[str, Rubric] = {
    "code_gen": Rubric(
        task_type="code_gen",
        weights=(
            DimensionWeight("correctness", 0.45, _h_correctness),
            DimensionWeight("completeness", 0.20, _h_completeness),
            DimensionWeight("format_conformance", 0.15, _h_format),
            DimensionWeight("tool_efficiency", 0.10, _h_tool_efficiency),
            DimensionWeight("self_reported_confidence", 0.10, _h_confidence),
        ),
        notes="Tests dominate; style is secondary.",
    ),
    "research": Rubric(
        task_type="research",
        weights=(
            DimensionWeight("correctness", 0.30, _h_correctness),
            DimensionWeight("completeness", 0.35, _h_completeness),
            DimensionWeight("format_conformance", 0.10, _h_format),
            DimensionWeight("tool_efficiency", 0.10, _h_tool_efficiency),
            DimensionWeight("self_reported_confidence", 0.15, _h_confidence),
        ),
        penalty=0.95,
        notes="Coverage matters more than raw correctness.",
    ),
    "summarization": Rubric(
        task_type="summarization",
        weights=(
            DimensionWeight("correctness", 0.30, _h_correctness),
            DimensionWeight("completeness", 0.25, _h_completeness),
            DimensionWeight("format_conformance", 0.30, _h_format),
            DimensionWeight("tool_efficiency", 0.05, _h_tool_efficiency),
            DimensionWeight("self_reported_confidence", 0.10, _h_confidence),
        ),
        notes="Length/format con