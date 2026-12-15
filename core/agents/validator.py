```python
"""ValidatorAgent — post-completion quality pass over agent tasks.

Runs as a post-completion hook on a configurable sample of finished tasks
(default 10%, stratified by ``task_type``). Each sampled task is scored by an
LLM validator that receives:

  * the original request
  * the final output
  * the tool trace

and returns a structured score::

    {
        "correctness": 0.0-1.0,
        "completeness": 0.0-1.0,
        "efficiency": 0.0-1.0,
        "notes": str,
        "should_have_used_tool_X": bool,
    }

Any score below ``SCORE_THRESHOLD`` (0.7) is persisted as a
``KnowledgeEntry`` of type ``"anti_pattern"`` tagged with the task signature.

Results are exposed via::

    ai-learn quality --sample 10%
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_SAMPLE_RATE: float = 0.10          # 10% of tasks
SCORE_THRESHOLD: float = 0.7               # below this -> anti_pattern entry
DEFAULT_STORE: Path = Path(".ai-learn")
DEFAULT_KNOWLEDGE_FILE: Path = DEFAULT_STORE / "knowledge.jsonl"
DEFAULT_TASK_FILE: Path = DEFAULT_STORE / "tasks.jsonl"

KNOWN_TOOLS: Sequence[str] = (
    "search",
    "read_file",
    "write_file",
    "run_shell",
    "http_get",
    "sql_query",
)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class TaskRecord:
    """A completed agent task, as persisted by the task runner."""

    task_id: str
    task_type: str
    request: str
    output: str
    tool_trace: List[Dict[str, Any]] = field(default_factory=list)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None

    @property
    def signature(self) -> str:
        """Stable, human-readable tag used to group anti-patterns."""
        tools = sorted({t.get("tool", "?") for t in self.tool_trace}) or ["none"]
        return f"{self.task_type}:{'+'.join(tools)}"

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "TaskRecord":
        return cls(
            task_id=str(raw["task_id"]),
            task_type=str(raw.get("task_type", "unknown")),
            request=str(raw.get("request", "")),
            output=str(raw.get("output", "")),
            tool_trace=list(raw.get("tool_trace", [])),
            started_at=raw.get("started_at"),
            finished_at=raw.get("finished_at"),
        )


@dataclass
class ValidationScore:
    correctness: float
    completeness: float
    efficiency: float
    notes: str
    should_have_used_tool_X: bool = False

    @property
    def composite(self) -> float:
        return round((self.correctness + self.completeness + self.efficiency) / 3.0, 4)

    @property
    def below_threshold(self) -> bool:
        return self.composite < SCORE_THRESHOLD

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def coerce(cls, raw: Mapping[str, Any]) -> "ValidationScore":
        def _clamp(v: Any) -> float:
            try:
                return max(0.0, min(1.0, float(v)))
            except (TypeError, ValueError):
                return 0.0

        return cls(
            correctness=_clamp(raw.get("correctness")),
            completeness=_clamp(raw.get("completeness")),
            efficiency=_clamp(raw.get("efficiency")),
            notes=str(raw.get("notes", "")),
            should_have_used_tool_X=bool(raw.get("should_have_used_tool_X", False)),
        )


@dataclass
class KnowledgeEntry:
    kind: str
    signature: str
    task_id: str
    task_type: str
    score: Dict[str, Any]
    notes: str
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Sampling
# --------------------------------------------------------------------------- #

def stratified_sample(
    tasks: Sequence[TaskRecord],
    sample_rate: float = DEFAULT_SAMPLE_RATE,
    seed: Optional[int] = None,
) -> List[TaskRecord]:
    """Sample ``sample_rate`` of tasks, stratified by ``task_type``.

    Each stratum is sampled independently so that rare task types are not
    drowned out by frequent ones. A stratum of size 1 is always included when
    the expected count rounds up to at least one.
    """
    if not 0.0 < sample_rate <= 1.0:
        raise ValueError(f"sample_rate must be in (0, 1], got {sample_rate}")

    rng = random.Random(seed)
    strata: Dict[str, List[TaskRecord]] = defaultdict(list)
    for task in tasks:
        strata[task.task_type].append(task)

    selected: List[TaskRecord] = []
    for task_type in sorted(strata):
        bucket = strata[task_type]
        n = max(1, round(len(bucket) * sample_rate)) if bucket else 0
        n = min(n, len(bucket))
        selected.extend(rng.sample(bucket, n))

    selected.sort(key=lambda t: t.task_id)
    return selected


def parse_sample_spec(spec: str) -> float:
    """Parse ``--sample`` values such as ``10%``, ``0.1`` or ``25``."""
    spec = str(spec).strip()
    if spec.endswith("%"):
        return float(spec[:-1]) / 100.0
    value = float(spec)
    return value / 100.0 if value > 1.0 else value


# --------------------------------------------------------------------------- #
# Validator
# --------------------------------------------------------------------------- #

ValidatorFn = Callable[[TaskRecord], Mapping[str, Any]]


class ValidatorAgent:
    """Post-completion quality validator.

    Parameters
    ----------
    validator:
        Callable taking a :class:`TaskRecord` and returning a raw mapping with
        keys ``correctness``, ``completeness``, ``efficiency``, ``notes`` and
        ``should_have_used_tool_X``. Defaults to a heuristic validator.
    sample_rate:
        Fraction of completed tasks to validate (default 10%).
    threshold:
        Composite score below which an ``anti_pattern`` entry is written.
    knowledge_file:
        JSONL sink for :class:`KnowledgeEntry` records.
    """

    def __init__(
        self,
        validator: Optional[ValidatorFn] = None,
        sample_rate: float = DEFAULT_SAMPLE_RATE,
        threshold: float = SCORE_THRESHOLD,
        knowledge_file: Path = DEFAULT_KNOWLEDGE_FILE,
        seed: Optional[int] = None,
    ) -> None:
        self.validator = validator or _heuristic_validator
        self.sample_rate = sample_rate
        self.threshold = threshold
        self.knowledge_file = Path(knowledge_file)
        self.seed = seed

    # -- public API -------------------------------------------------------- #

    def run(self, tasks: Sequence[TaskRecord]) -> Dict[str, Any]:
        """Validate a stratified sample and persist anti-patterns."""
        sample = stratified_sample(tasks, self.sample_rate, self.seed)
        results: List[Dict[str, Any]] = []
        anti_patterns: List[KnowledgeEntry] = []

        for task in sample:
            raw = self.validator(task)
            score = ValidationScore.coerce(raw)
            if score.composite < self.threshold:
                entry = KnowledgeEntry(
                    kind="anti_pattern",
                    signature=task.signature,
                    task_id=task.task_id,
                    task_type=task.task_type,
                    score=score.to_dict(),
                    notes=score.notes,
                )
                anti_patterns.append(entry)
            results.append(
                {
                    "task_id": task.task_id,
                    "task_type": task.task_type