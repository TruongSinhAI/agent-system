```python
"""SelfJudge: cheap-model self-scoring of completed tasks, plus quality reporting.

Adds:
  * SelfJudge agent -- samples a random 5% of completed tasks, scores them 1-5 on
    correctness / completeness / efficiency with a cheap model, and appends
    verdicts to quality/scores.jsonl.
  * `quality report [--days 7]` -- prints mean score, score distribution and the
    lowest-scoring 10 task traces with their input signatures.
  * Auto-filed knowledge entries for tasks scoring 5 ('exemplar') or 1
    ('anti_exemplar').
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

SCORES_PATH = Path("quality/scores.jsonl")
KNOWLEDGE_PATH = Path("quality/knowledge.jsonl")
SAMPLE_FRACTION = 0.05
RUBRIC_MIN, RUBRIC_MAX = 1, 5
RUBRIC_DIMENSIONS = ("correctness", "completeness", "efficiency")
LOWEST_TRACE_COUNT = 10

CHEAP_MODEL = "cheap-model-v1"


# --------------------------------------------------------------------------- #
# Verdict model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Verdict:
    task_id: str
    score: int
    dimensions: Mapping[str, int]
    rationale: str
    input_signature: str
    trace_ref: str
    model: str
    judged_at: str

    def to_json(self) -> str:
        return json.dumps(
            {
                "task_id": self.task_id,
                "score": self.score,
                "dimensions": dict(self.dimensions),
                "rationale": self.rationale,
                "input_signature": self.input_signature,
                "trace_ref": self.trace_ref,
                "model": self.model,
                "judged_at": self.judged_at,
            },
            sort_keys=True,
        )


# --------------------------------------------------------------------------- #
# Cheap-model judge
# --------------------------------------------------------------------------- #
def _clamp(value: Any, lo: int = RUBRIC_MIN, hi: int = RUBRIC_MAX) -> int:
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return lo
    return max(lo, min(hi, n))


def cheap_judge(prompt: str) -> Mapping[str, Any]:
    """Default cheap-model call. Override via SelfJudge(judge=...)."""
    return {"correctness": 3, "completeness": 3, "efficiency": 3, "rationale": "no-op judge"}


class SelfJudge:
    """Scores a random sample of completed tasks on a 1-5 rubric."""

    def __init__(
        self,
        *,
        scores_path: Path = SCORES_PATH,
        knowledge_path: Path = KNOWLEDGE_PATH,
        judge: Callable[[str], Mapping[str, Any]] = cheap_judge,
        model: str = CHEAP_MODEL,
        sample_fraction: float = SAMPLE_FRACTION,
        rng: random.Random | None = None,
    ) -> None:
        self.scores_path = Path(scores_path)
        self.knowledge_path = Path(knowledge_path)
        self.judge = judge
        self.model = model
        self.sample_fraction = max(0.0, min(1.0, sample_fraction))
        self.rng = rng or random.Random()

    # -- sampling ---------------------------------------------------------- #
    def sample(self, tasks: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        pool = [t for t in tasks if t.get("status") == "completed"]
        n = int(len(pool) * self.sample_fraction)
        if pool and n == 0:
            n = 1  # always judge something when there is anything to judge
        return self.rng.sample(pool, min(n, len(pool)))

    # -- scoring ----------------------------------------------------------- #
    def score_task(self, task: Mapping[str, Any]) -> Verdict:
        dims = self.judge(_prompt_for(task))
        per_dim = {d: _clamp(dims.get(d, RUBRIC_MIN)) for d in RUBRIC_DIMENSIONS}
        score = _clamp(statistics.fmean(per_dim.values()))
        return Verdict(
            task_id=str(task["task_id"]),
            score=score,
            dimensions=per_dim,
            rationale=str(dims.get("rationale", "")),
            input_signature=str(task.get("input_signature", "")),
            trace_ref=str(task.get("trace_ref", "")),
            model=self.model,
            judged_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def run(self, tasks: Sequence[Mapping[str, Any]]) -> list[Verdict]:
        verdicts = [self.score_task(t) for t in self.sample(tasks)]
        self._append_scores(verdicts)
        self._file_knowledge(verdicts)
        return verdicts

    # -- persistence ------------------------------------------------------- #
    def _append_scores(self, verdicts: Iterable[Verdict]) -> None:
        self.scores_path.parent.mkdir(parents=True, exist_ok=True)
        with self.scores_path.open("a", encoding="utf-8") as fh:
            for v in verdicts:
                fh.write(v.to_json() + "\n")

    def _file_knowledge(self, verdicts: Iterable[Verdict]) -> None:
        self.knowledge_path.parent.mkdir(parents=True, exist_ok=True)
        with self.knowledge_path.open("a", encoding="utf-8") as fh:
            for v in verdicts:
                if v.score == RUBRIC_MAX:
                    tag = "exemplar"
                elif v.score == RUBRIC_MIN:
                    tag = "anti_exemplar"
                else:
                    continue
                fh.write(
                    json.dumps(
                        {
                            "tag": tag,
                            "task_id": v.task_id,
                            "score": v.score,
                            "input_signature": v.input_signature,
                            "trace_ref": v.trace_ref,
                            "rationale": v.rationale,
                            "filed_at": v.judged_at,
                        },
                        sort_keys=True,
                    )
                    + "\n"
                )


def _prompt_for(task: Mapping[str, Any]) -> str:
    return (
        "Score this completed task 1-5 on correctness, completeness and "
        f"efficiency.\nINPUT: {task.get('input_signature', '')}\n"
        f"TRACE: {task.get('trace_ref', '')}\nOUTPUT: {task.get('output', '')}"
    )


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def quality_report(
    days: int = 7,
    *,
    scores_path: Path = SCORES_PATH,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    rows = [
        r
        for r in _read_jsonl(Path(scores_path))
        if datetime.fromisoformat(r["judged_at"]) >= cutoff
    ]
    if not rows:
        return f"No verdicts in the last {days} days."

    scores = [int(r["score"]) for r in rows]
    lines = [
        f"SelfJudge report -- last {days} days",
        f"verdicts: {len(rows)}",
        f"mean score: {statistics.fmean(scores):.2f}",
        "distribution:",
    ]
    for s in range(RUBRIC_MIN, RUBRIC_MAX + 1):
        n = scores.count(s)
        lines.append(f"  {s}: {n:>5} {'#' * min(n, 60)}")

    worst = sorted(rows, key=lambda r: (int(r["score"]), r["judged_at"]))[:LOWEST_TRACE_COUNT]
    lines.append(f"lowest-scoring {len(worst)} traces:")
    for r in worst:
        lines.append(
            f"  {r['score']} {r['task_id']} sig={r.get('input_signature', '')} "
            f"trace={r.get('