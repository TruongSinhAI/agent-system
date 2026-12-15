```python
"""quality/scoring.py

Quality scoring for agent tasks.

The raw success rate is binary and saturates at 100%, so it carries no signal.
This module derives three informative metrics per task and folds them into a
single `quality_score` in [0, 1], then aggregates it into a p10/p50/p90 trend
with a low-tail alert.

Derived metrics
---------------
1. self_consistency  -- rerun the task's final step at temperature 0 and compare
                        outputs; similarity in [0, 1].
2. revision_count    -- how many times the agent re-edited its own output before
                        committing; higher is worse.
3. human_override    -- set when the task is re-issued within 10 minutes with a
                        similar prompt_hash.

Aggregation
-----------
`quality_score = 0.50 * self_consistency
               * (0.60 + 0.40 * exp(-revision_count))
               * (1.0 if not human_override else 0.5)`

Trend: daily p10/p50/p90 of quality_score.
Alert: p10 < 0.60 for 3 consecutive days.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

# --- thresholds / weights ---------------------------------------------------

OVERRIDE_WINDOW_SECONDS = 10 * 60  # 10 minutes
PROMPT_HASH_SIMILARITY = 0.85      # trigram similarity for "similar prompt_hash"
P10_ALERT_THRESHOLD = 0.60
P10_ALERT_CONSECUTIVE_DAYS = 3

W_SELF_CONSISTENCY = 0.50
REVISION_DECAY = 0.40              # penalty = 0.6 + 0.4 * exp(-revision_count)
OVERRIDE_PENALTY = 0.50


# --- helpers ----------------------------------------------------------------

def trigram_similarity(a: str, b: str) -> float:
    """Jaccard similarity over character trigrams; 1.0 for identical strings."""
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0

    def grams(s: str) -> set[str]:
        pad = f"  {s} "
        return {pad[i:i + 3] for i in range(len(pad) - 2)}

    ga, gb = grams(a), grams(b)
    union = ga | gb
    if not union:
        return 0.0
    return len(ga & gb) / len(union)


def output_similarity(a: str, b: str) -> float:
    """Blend exact match, line-set overlap and trigram similarity into [0, 1]."""
    if a == b:
        return 1.0
    la = [ln.strip() for ln in a.splitlines() if ln.strip()]
    lb = [ln.strip() for ln in b.splitlines() if ln.strip()]
    sa, sb = set(la), set(lb)
    union = sa | sb
    line_overlap = len(sa & sb) / len(union) if union else 0.0
    return 0.5 * line_overlap + 0.5 * trigram_similarity(a, b)


# --- model ------------------------------------------------------------------

@dataclass
class TaskRun:
    task_id: str
    prompt_hash: str
    prompt_text: str
    committed_at: datetime
    final_step_output: str
    rerun_outputs: Sequence[str] = field(default_factory=tuple)
    revision_count: int = 0
    success: bool = False


@dataclass
class ScoredTask:
    task_id: str
    committed_at: datetime
    quality_score: float
    self_consistency: float
    revision_count: int
    human_override: bool


# --- per-task scoring -------------------------------------------------------

def self_consistency_score(outputs: Sequence[str]) -> float:
    """Similarity of the temperature-0 reruns against the committed output."""
    if not outputs:
        return 0.0
    base = outputs[0]
    return sum(output_similarity(base, o) for o in outputs[1:]) / max(1, len(outputs) - 1) \
        if len(outputs) > 1 else 1.0


def detect_human_override(task: TaskRun, recent: Iterable[TaskRun]) -> bool:
    """True if the task was re-issued within 10 minutes with a similar prompt."""
    for other in recent:
        if other.task_id == task.task_id:
            continue
        dt = (task.committed_at - other.committed_at).total_seconds()
        if 0 <= dt <= OVERRIDE_WINDOW_SECONDS:
            if trigram_similarity(task.prompt_text, other.prompt_text) >= PROMPT_HASH_SIMILARITY:
                return True
    return False


def score_task(task: TaskRun, recent: Iterable[TaskRun]) -> ScoredTask:
    sc = self_consistency_score([task.final_step_output, *task.rerun_outputs])
    override = detect_human_override(task, recent)
    revision_penalty = 0.60 + 0.40 * math.exp(-max(0, task.revision_count))
    score = W_SELF_CONSISTENCY * sc * revision_penalty * (OVERRIDE_PENALTY if override else 1.0)
    return ScoredTask(
        task_id=task.task_id,
        committed_at=task.committed_at,
        quality_score=max(0.0, min(1.0, score)),
        self_consistency=sc,
        revision_count=task.revision_count,
        human_override=override,
    )


def score_tasks(tasks: Sequence[TaskRun]) -> list[ScoredTask]:
    return [score_task(t, tasks) for t in tasks]


# --- trend aggregation ------------------------------------------------------

def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile; q in [0, 1]."""
    if not values:
        return 0.0
    xs = sorted(values)
    pos = (len(xs) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return xs[int(pos)]
    return xs[lo] + (xs[hi] - xs[lo]) * (pos - lo)


def daily_trend(scored: Sequence[ScoredTask]) -> list[dict]:
    """One row per UTC day: {date, p10, p50, p90, n}."""
    by_day: dict[datetime, list[float]] = {}
    for s in scored:
        day = s.committed_at.astimezone(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0)
        by_day.setdefault(day, []).append(s.quality_score)
    return [
        {
            "date": day.date().isoformat(),
            "