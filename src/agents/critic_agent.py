```python
"""CriticAgent: asynchronous quality review for completed task runs.

The CriticAgent samples successful tasks, judges the resulting tool chain
against the original prompt, and feeds the verdict back into the pattern
knowledge base:

  * score < 4  -> append a `quality_flag` record to `knowledge/patterns.jsonl`
                  linked to the pattern by `prompt_hash`
  * score == 5 -> increment `endorsement_count` on the matching pattern

`kb endorse --min 5` then promotes every pattern whose endorsement count
meets the threshold into a playbook entry.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Sequence

KNOWLEDGE_DIR = Path("knowledge")
PATTERNS_FILE = KNOWLEDGE_DIR / "patterns.jsonl"
PLAYBOOKS_FILE = KNOWLEDGE_DIR / "playbooks.json"

CRITIC_SAMPLE_RATE = 0.10
ENDORSEMENT_SCORE = 5
QUALITY_FLAG_THRESHOLD = 4

RATING_SCALE = (1, 2, 3, 4, 5)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class TaskRun:
    """A completed task execution eligible for critique."""

    task_id: str
    prompt: str
    tool_chain: list[str]
    final_output: str
    succeeded: bool = True
    started_at: float = field(default_factory=time.time)


@dataclass
class CriticVerdict:
    """Result of one CriticAgent evaluation."""

    task_id: str
    prompt_hash: str
    score: int
    rationale: str
    missed_constraints: list[str]
    model: str = "critic-v1"

    def __post_init__(self) -> None:
        if self.score not in RATING_SCALE:
            raise ValueError(f"score must be one of {RATING_SCALE}, got {self.score!r}")
        self.rationale = self.rationale.strip().splitlines()[0] if self.rationale else ""


@dataclass
class Pattern:
    """A recurring tool chain keyed by the hash of its originating prompt."""

    prompt_hash: str
    tool_chain: list[str]
    hits: int = 0
    endorsement_count: int = 0
    quality_flags: int = 0
    last_score: int | None = None
    promoted: bool = False

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def prompt_hash(prompt: str) -> str:
    """Stable short hash used to link critiques, patterns and flags."""
    return hashlib.sha256(prompt.strip().encode("utf-8")).hexdigest()[:16]


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    return records


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


# --------------------------------------------------------------------------- #
# CriticAgent
# --------------------------------------------------------------------------- #
class CriticAgent:
    """Runs asynchronously on a random 10% sample of successful tasks."""

    def __init__(
        self,
        kb: "KnowledgeBase",
        *,
        sample_rate: float = CRITIC_SAMPLE_RATE,
        rng: random.Random | None = None,
        judge: Callable[[TaskRun], Awaitable[CriticVerdict]] | None = None,
        concurrency: int = 4,
    ) -> None:
        if not 0.0 <= sample_rate <= 1.0:
            raise ValueError("sample_rate must be between 0.0 and 1.0")
        self.kb = kb
        self.sample_rate = sample_rate
        self.rng = rng or random.Random()
        self.judge = judge or self._default_judge
        self.concurrency = concurrency

    # -- sampling ---------------------------------------------------------- #
    def should_sample(self, run: TaskRun) -> bool:
        """True when a successful run is picked for critique (10% by default)."""
        return run.succeeded and self.rng.random() < self.sample_rate

    def sample(self, runs: Sequence[TaskRun]) -> list[TaskRun]:
        return [run for run in runs if self.should_sample(run)]

    # -- evaluation -------------------------------------------------------- #
    async def critique(self, run: TaskRun) -> CriticVerdict:
        verdict = await self.judge(run)
        self.kb.record_verdict(verdict)
        return verdict

    async def critique_many(self, runs: Iterable[TaskRun]) -> list[CriticVerdict]:
        selected = self.sample(runs)
        semaphore = asyncio.Semaphore(self.concurrency)

        async def guarded(run: TaskRun) -> CriticVerdict:
            async with semaphore:
                return await self.critique(run)

        return list(await asyncio.gather(*(guarded(run) for run in selected)))

    # -- default heuristic judge ------------------------------------------- #
    async def _default_judge(self, run: TaskRun) -> CriticVerdict:
        """Placeholder judge; swap in an LLM call in production."""
        missing = [
            constraint
            for constraint in _extract_constraints(run.prompt)
            if constraint.lower() not in run.final_output.lower()
        ]
        if missing:
            score = 3
            rationale = "Output omits an explicit constraint from the prompt."
        elif len(run.tool_chain) > 6:
            score = 4
            rationale = "Correct output but the tool chain is longer than necessary."
        else:
            score = 5
            rationale = "Satisfies every stated constraint with a minimal tool chain."
        await asyncio.sleep(0)
        return CriticVerdict(
            task_id=run.task_id,
            prompt_hash=prompt_hash(run.prompt),
            score=score,
            rationale=rationale,
            missed_constraints=missing,
        )


def _extract_constraints(prompt: str) -> list[str]:
    """Very small constraint extractor used by the placeholder judge."""
    markers = ("must", "should", "never", "always", "only")
    return [
        line.strip()
        for line in prompt.splitlines()
        if line.strip().lower().startswith(markers)
    ]


# --------------------------------------------------------------------------- #
# Knowledge base
# --------------------------------------------------------------------------- #
class KnowledgeBase:
    """Owns `knowledge/patterns.jsonl` and the derived playbook file."""

    def __init__(self, patterns_file: Path = PATTERNS_FILE,
                 playbooks_file: Path = PLAYBOOKS_FILE) -> None:
        self.patterns_file = patterns_file
        self.playbooks_file = playbooks_file

    # -- pattern index ----------------------------------------------------- #
    def index(self) -> dict[str, Pattern]:
        index: dict[str, Pattern] = {}
        for record in _read_jsonl(self.patterns_file):
            kind = record.get("type")
            if kind == "pattern":
                pattern = Pattern(**{k: v for k, v in record.items() if k != "type"})
                existing = index.get(pattern.prompt_hash)
                if existing:
                    existing.hits += pattern.hits
                    existing.endorsement_count += pattern.endorsement_count
                    existing.quality_flags += pattern.quality_flags
                else:
                    index[pattern.prompt_hash] = pattern
        return index

    def get_or_create(self, run: TaskRun) -> Pattern:
        index = self.index()
        key = prompt_hash(run.prompt)
        pattern = index.get(key)
        if pattern is None:
            pattern = Pattern(prompt_hash=key, tool_chain=list(run.tool_chain), hits