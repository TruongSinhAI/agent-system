"""Weekly quality digest and rubric-based task scoring.

Implements:

* ``score(task, result) -> {"correctness", "completeness", "efficiency"}``
  using deterministic checks only (output length vs. requirement, tool calls
  used vs. minimum viable, retries used, tokens per unit output).
* Persistence of every score to ``data/telemetry/scores.jsonl``.
* A ``quality_trend`` series derived from the persisted scores.
* ``src/reports/weekly_digest.py`` markdown digest containing: task volume by
  type, quality trend, near-miss reason-code histogram, top 5 KB additions and
  the 3 lowest-scoring task types with their recurring failure modes.
* Scheduling entry point: ``improve digest --weekly``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(os.environ.get("IMPROVE_REPO_ROOT", Path.cwd()))
TELEMETRY_DIR = REPO_ROOT / "data" / "telemetry"
SCORES_PATH = TELEMETRY_DIR / "scores.jsonl"
KB_LOG_PATH = TELEMETRY_DIR / "kb_additions.jsonl"
TASK_LOG_PATH = TELEMETRY_DIR / "tasks.jsonl"
DIGEST_DIR = REPO_ROOT / "data" / "reports"

# --------------------------------------------------------------------------- #
# Rubric constants (deterministic; no model calls, no randomness)
# --------------------------------------------------------------------------- #

SCORE_WEIGHTS: Dict[str, float] = {
    "correctness": 0.50,
    "completeness": 0.30,
    "efficiency": 0.20,
}

#: Fraction of the required output length below which correctness is penalised.
LENGTH_TOLERANCE = 0.85
#: Tool calls below this are "minimum viable"; below half is a completeness hit.
MIN_VIABLE_TOOL_CALLS = 2
#: Retries beyond this count start to cost efficiency.
RETRY_BUDGET = 2
#: Tokens per 1000 characters of output; above this is inefficient.
TOKENS_PER_KCHAR_BUDGET = 1200.0
#: Near-miss = score in this band but not fully passing.
NEAR_MISS_BAND = (0.60, 0.85)
PASS_THRESHOLD = 0.85

REASON_CODES: Tuple[str, ...] = (
    "short_output",
    "missing_required_section",
    "missing_artifact",
    "under_tool_budget",
    "over_tool_budget",
    "retry_storm",
    "token_bloat",
    "schema_violation",
    "empty_result",
    "timeout",
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _ratio(actual: float, target: float) -> float:
    if target <= 0:
        return 1.0
    return actual / target


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                print(
                    f"[weekly_digest] skipping malformed line {lineno} in {path}",
                    file=sys.stderr,
                )
    return out


def _append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    _ensure_parent(path)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #


@dataclass
class ScoreRecord:
    task_id: str
    task_type: str
    ts: str
    correctness: float
    completeness: float
    efficiency: float
    composite: float
    reason_codes: List[str] = field(default_factory=list)
    metrics: Dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "ts": self.ts,
            "correctness": round(self.correctness, 4),
            "completeness": round(self.completeness, 4),
            "efficiency": round(self.efficiency, 4),
            "composite": round(self.composite, 4),
            "reason_codes": self.reason_codes,
            "metrics": {k: round(v, 4) for k, v in self.metrics.items()},
        }


def score(task: Mapping[str, Any], result: Mapping[str, Any]) -> Dict[str, float]:
    """Deterministic rubric score for a completed task.

    ``task`` may carry: ``id``, ``type``, ``requirement_chars``,
    ``min_tool_calls``, ``required_sections``, ``required_artifacts``.
    ``result`` may carry: ``output``, ``tool_calls``, ``retries``,
    ``tokens``, ``sections``, ``artifacts``, ``error``.
    """
    output = str(result.get("output") or "")
    required_chars = float(task.get("requirement_chars") or 0)
    min_tools = float(task.get("min_tool_calls") or MIN_VIABLE_TOOL_CALLS)
    tool_calls = float(result.get("tool_calls") or 0)
    retries = float(result.get("retries") or 0)
    tokens = float(result.get("tokens") or 0)
    sections