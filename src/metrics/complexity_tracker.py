"""Task-difficulty scoring and `report --difficulty` mode.

Scores each task 1-5 from four signals:
  * number of tool calls
  * number of steps
  * presence of retries
  * token/latency cost

Scores are persisted to ``metrics/difficulty.jsonl``.  ``report --difficulty``
prints a weekly summary containing the success rate per difficulty bucket and
the mean difficulty of the last 7 days, and flags any week whose mean
difficulty drops more than 20% below the trailing 30-day mean.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

METRICS_PATH = Path("metrics/difficulty.jsonl")

DIFFICULTY_BUCKETS: Tuple[Tuple[int, int], ...] = (
    (1, 1),
    (2, 2),
    (3, 3),
    (4, 4),
    (5, 5),
)

# Signal weights (must sum to 1.0).
WEIGHT_TOOL_CALLS = 0.30
WEIGHT_STEPS = 0.25
WEIGHT_RETRIES = 0.20
WEIGHT_COST = 0.25

# Thresholds used to map a raw signal onto a 0..1 sub-score.
TOOL_CALL_CAP = 40
STEP_CAP = 30
RETRY_PENALTY_FREE = 0
RETRY_PENALTY_MAX = 5
COST_CAP_TOKENS = 200_000
COST_CAP_LATENCY_S = 900.0

DROP_THRESHOLD = 0.20  # flag when weekly mean is >20% below trailing 30-day mean
RECENT_WINDOW_DAYS = 7
TRAILING_WINDOW_DAYS = 30


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _ratio(value: Optional[float], cap: float) -> float:
    if value is None or cap <= 0:
        return 0.0
    return _clamp(float(value) / float(cap))


def score_tool_calls(tool_calls: Optional[int]) -> float:
    """0..1 sub-score for the number of tool calls."""
    return _ratio(tool_calls, TOOL_CALL_CAP)


def score_steps(steps: Optional[int]) -> float:
    """0..1 sub-score for the number of steps."""
    return _ratio(steps, STEP_CAP)


def score_retries(retries: Optional[int]) -> float:
    """0..1 sub-score for retries (0 retries -> 0, >=RETRY_PENALTY_MAX -> 1)."""
    if not retries:
        return 0.0
    return _clamp((float(retries) - RETRY_PENALTY_FREE) / RETRY_PENALTY_MAX)


def score_cost(tokens: Optional[int], latency_s: Optional[float]) -> float:
    """0..1 sub-score for token/latency cost (both components averaged)."""
    token_part = _ratio(tokens, COST_CAP_TOKENS)
    latency_part = _ratio(latency_s, COST_CAP_LATENCY_S)
    return _clamp(0.5 * token_part + 0.5 * latency_part)


def combine_signals(
    tool_calls: Optional[int],
    steps: Optional[int],
    retries: Optional[int],
    tokens: Optional[int],
    latency_s: Optional[float],
) -> float:
    """Weighted combination of the four signal sub-scores, in 0..1."""
    total = (
        WEIGHT_TOOL_CALLS * score_tool_calls(tool_calls)
        + WEIGHT_STEPS * score_steps(steps)
        + WEIGHT_RETRIES * score_retries(retries)
        + WEIGHT_COST * score_cost(tokens, latency_s)
    )
    return _clamp(total)


def to_bucket(score01: float) -> int:
    """Map a 0..1 score onto a 1-5 difficulty bucket."""
    bucket = int(round(1 + score01 * 4))
    return max(1, min(5, bucket))


@dataclass
class DifficultyScore:
    task_id: str
    difficulty: int
    score01: float
    signals: Dict[str, float]
    tool_calls: int
    steps: int
    retries: int
    tokens: int
    latency_s: float
    success: bool
    scored_at: str

    def to_record(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "difficulty": self.difficulty,
            "score": round(self.score01, 4),
            "signals": {k: round(v, 4) for k, v in self.signals.items()},
            "tool_calls": self.tool_calls,
            "steps": self.steps,
            "retries": self.retries,
            "tokens": self.tokens,
            "latency_s": round(self.latency_s, 3),
            "success": self.success,
            "scored_at": self.scored_at,
        }


def score_task(
    task_id: str,
    *,
    tool_calls: int = 0,
    steps: int = 0,
    retries: int = 0,
    tokens: int = 0,
    latency_s: float = 0.0,
    success: bool = False,
    scored_at: Optional[datetime] = None,
) -> DifficultyScore:
    """Score a single task and return its 1-5 difficulty."""
    signals = {
        "tool_calls": score_tool_calls(tool_calls),
        "steps": score_steps(steps),
        "retries": score_retries(retries),
        "cost": score_cost(tokens, latency_s),
    }
    score01 = combine_signals(tool_calls, steps, retries, tokens, latency_s)
    stamp = scored_at or datetime.now(timezone.utc)
    return DifficultyScore(
        task_id=task_id,
        difficulty=to_bucket(score01),
        score01=score01,
        signals=signals,
        tool_calls=tool_calls,
        steps=steps,
        retries=retries,
        tokens=tokens,
        latency_s=latency_s,
        success=success,
        scored_at=stamp.astimezone(timezone.utc).isoformat(),
    )


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def append_scores(scores: Sequence[DifficultyScore], path: Path = METRICS_PATH) -> None:
    """Append scored tasks to the JSONL metrics log."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for score in scores:
            handle.write(json.dumps(score.to_record(), sort_keys=True) + "\n")


def load_scores(path: Path = METRICS_PATH) -> List[Dict[str, Any]]:
    """Read every persisted difficulty record (best-effort, skips bad lines)."""
    if not path.exists():
        return []
    records: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def _parse_ts(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    except (ValueError, AttributeError):
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def _week_start(day: datetime) -> date:
    return (day - timedelta(days=day.weekday())).date()


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
@dataclass
class WeekSummary:
    week: date
    tasks: int
    successes: int
    mean_difficulty: float
    bucket_success: Dict[int, Tuple[int, int]] = field(default_factory=dict)
    flagged: bool = False
    trailing_mean: Optional[float] = None
    drop_pct: Optional[float