```python
"""QualityJudgeAgent — sampled output scoring, quality reporting, and triage routing.

Adds:
  * `QualityJudgeAgent`: samples 5% of tasks (stratified by task_type, minimum 10/day),
    scores output 1-5 on {completeness, correctness, relevance} via a rubric prompt,
    and appends results to `data/quality_scores.jsonl`.
  * `quality report` CLI: daily mean score, per-task-type breakdown, 14-day trend line.
  * Routing: any task scoring <= 2 is routed into the knowledge base with the tag
    `quality_review` for human or agent triage.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

SCORES_PATH = Path("data/quality_scores.jsonl")
KNOWLEDGE_BASE_PATH = Path("data/knowledge_base.jsonl")

SAMPLE_RATE = 0.05
MIN_SAMPLE_PER_DAY = 10
TRIAGE_THRESHOLD = 2
TRIAGE_TAG = "quality_review"
TREND_DAYS = 14

DIMENSIONS = ("completeness", "correctness", "relevance")

RUBRIC_PROMPT = """You are a strict quality judge. Score the OUTPUT for the TASK below.

TASK:
{task}

OUTPUT:
{output}

Score each dimension as an integer 1-5 using this rubric:
  5 = excellent: fully meets the dimension, no gaps or errors
  4 = good: meets the dimension with minor, non-blocking gaps
  3 = acceptable: partially meets the dimension; noticeable gaps
  2 = poor: fails the dimension in a way a reviewer would notice
  1 = unusable: dimension is absent or wrong

Dimensions:
  completeness  - all required parts of the task are addressed
  correctness   - facts, logic, and code/claims are accurate
  relevance     - the output stays on task and adds no filler

Respond with ONLY JSON:
{{"completeness": <int>, "correctness": <int>, "relevance": <int>, "rationale": "<= 40 words"}}
"""


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class QualityScore:
    task_id: str
    task_type: str
    day: str
    completeness: int
    correctness: int
    relevance: int
    mean_score: float
    sampled_at: str
    model: str = "rubric-judge-v1"
    rationale: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


# --------------------------------------------------------------------------- #
# Rubric client (pluggable; deterministic stub keeps tests hermetic)
# --------------------------------------------------------------------------- #
class RubricClient:
    """Calls an LLM with the rubric prompt. Override `complete` for a real model."""

    def __init__(self, model: str = "rubric-judge-v1", seed: int = 0) -> None:
        self.model = model
        self._rng = random.Random(seed)

    def complete(self, prompt: str) -> dict:
        raise NotImplementedError("Wire RubricClient.complete to your LLM of choice.")


class HeuristicRubricClient(RubricClient):
    """Deterministic fallback scorer used when no LLM is configured."""

    def complete(self, prompt: str) -> dict:
        digest = 0
        for ch in prompt:
            digest = (digest * 31 + ord(ch)) & 0xFFFFFFFF
        scores = {dim: 1 + (digest >> (i * 4)) % 5 for i, dim in enumerate(DIMENSIONS)}
        scores["rationale"] = "heuristic fallback score"
        return scores


# --------------------------------------------------------------------------- #
# Agent
# --------------------------------------------------------------------------- #
class QualityJudgeAgent:
    """Samples tasks and scores their outputs against the rubric."""

    def __init__(
        self,
        scores_path: Path = SCORES_PATH,
        kb_path: Path = KNOWLEDGE_BASE_PATH,
        client: Optional[RubricClient] = None,
        sample_rate: float = SAMPLE_RATE,
        min_sample_per_day: int = MIN_SAMPLE_PER_DAY,
        seed: Optional[int] = None,
    ) -> None:
        self.scores_path = Path(scores_path)
        self.kb_path = Path(kb_path)
        self.client = client or HeuristicRubricClient()
        self.sample_rate = sample_rate
        self.min_sample_per_day = min_sample_per_day
        self._rng = random.Random(seed)

    # -- sampling ---------------------------------------------------------- #
    def stratified_sample(
        self, tasks: Sequence[dict], day: str
    ) -> List[dict]:
        """5% of tasks, stratified by task_type, with a floor of 10 per day."""
        by_type: Dict[str, List[dict]] = defaultdict(list)
        for task in tasks:
            by_type[str(task.get("task_type", "unknown"))].append(task)

        sampled: List[dict] = []
        for task_type, group in sorted(by_type.items()):
            n = max(1, math.ceil(len(group) * self.sample_rate))
            sampled.extend(self._rng.sample(group, min(n, len(group))))

        if len(sampled) < self.min_sample_per_day and tasks:
            chosen_ids = {t["task_id"] for t in sampled}
            remainder = [t for t in tasks if t["task_id"] not in chosen_ids]
            self._rng.shuffle(remainder)
            sampled.extend(remainder[: self.min_sample_per_day - len(sampled)])

        return sampled

    # -- scoring ------------------------------------------------------------ #
    def score_task(self, task: dict, day: str) -> QualityScore:
        prompt = RUBRIC_PROMPT.format(
            task=task.get("prompt", ""), output=task.get("output", "")
        )
        result = self.client.complete(prompt)
        dims = {d: self._clamp(result.get(d, 3)) for d in DIMENSIONS}
        return QualityScore(
            task_id=str(task["task_id"]),
            task_type=str(task.get("task_type", "unknown")),
            day=day,
            sampled_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            model=self.client.model,
            rationale=str(result.get("rationale", ""))[:240],
            **dims,
            mean_score=round(sum(dims.values()) / len(DIMENSIONS), 2),
        )

    @staticmethod
    def _clamp(value: object) -> int:
        try:
            return max(1, min(5, int(value)))
        except (TypeError, ValueError):
            return 3

    # -- persistence + routing --------------------------------------------- #
    def run(self, tasks: Sequence[dict], day: Optional[str] = None) -> List[QualityScore]:
        day = day or date.today().isoformat()
        sampled = self.stratified_sample(tasks, day)
        results = [self.score_task(t, day) for t in sampled]

        self.scores_path.parent.mkdir(parents=True, exist_ok=True)
        with self.scores_path.open("a", encoding="utf-8") as fh:
            for score in results:
                fh.write(score.to_json() + "\n")

        triaged = [s for s in results if s.mean_score <= TRIAGE_THRESHOLD]
        if triaged:
            self._route_to_kb(triaged, tasks)
        return results

    def _route_to_kb(self, scores: Sequence[QualityScore], tasks: Sequence[dict]) -> None:
        by_id = {str(t["task_id"]): t for t in tasks}
        self.kb_path.parent.mkdir(parents=True, exist_ok=True)
        with self.kb_path.open("a", encoding="utf-8") as fh:
            for score in scores:
                task = by_id.get(score.task_id, {})
                fh.write(
                    json.dumps(
                        {
                            "kind": "triage",
                            "tag": TRIAGE_TAG,
                            "task_id": score.task_id,
                            "task_type": score.task_type,
                            "day": score.day,
                            "mean_score": score.mean_score,
                            "scores": {d: getattr(score, d) for d in DIMENSIONS},
                            "prompt": task.get("prompt", ""),
                            "output": task.get("output", ""),
                            "rationale": score.rationale,
                            "status": "open",
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
