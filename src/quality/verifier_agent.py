```python
"""Lightweight LLM-as-judge quality verifier.

Samples a configurable fraction of completed tasks (default: 10%, capped at
20/day), scores them against a 1-5 rubric on three axes -- correctness,
completeness, and instruction-following -- and persists the results in
``quality_scores.db``.

Tasks whose overall score is <= 2 are routed to a human review queue at
``reviews/pending/`` and rolled up into a weekly digest written to
``reports/quality_weekly.md``.

Wiring
------
    from quality_verifier import QualityVerifier

    verifier = QualityVerifier.from_config("agent.yaml")
    verifier.on_task_completed(task)          # samples + scores when selected
    print(verifier.build_report())            # `agent quality --report`
    verifier.emit_weekly_digest()             # cron / `agent quality --digest`
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import logging
import os
import random
import sqlite3
import statistics
import textwrap
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

log = logging.getLogger("agent.quality")

__all__ = [
    "Rubric",
    "ScoreRecord",
    "QualityVerifier",
    "QualityConfig",
    "main",
]


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

#: Overall scores at or below this value are routed to reviews/pending/.
REVIEW_THRESHOLD = 2

#: Lowest value on the 1-5 rubric scale.
RUBRIC_MIN = 1
#: Highest value on the 1-5 rubric scale.
RUBRIC_MAX = 5


@dataclasses.dataclass(frozen=True)
class QualityConfig:
    """Sampling and routing settings for the verifier.

    Attributes:
        sample_fraction: Share of completed tasks to judge, e.g. ``0.10``.
        daily_cap: Hard ceiling on judgments per calendar day (``20``).
        db_path: SQLite database holding score history.
        review_dir: Review queue root; low scorers land in ``<review_dir>/pending``.
        report_path: Weekly digest markdown target.
        judge_model: Model identifier used for the LLM-as-judge call.
        seed: Optional RNG seed, for reproducible sampling in tests.
    """

    sample_fraction: float = 0.10
    daily_cap: int = 20
    db_path: Path = Path("quality_scores.db")
    review_dir: Path = Path("reviews")
    report_path: Path = Path("reports/quality_weekly.md")
    judge_model: str = "gpt-4o-mini"
    seed: int | None = None

    @classmethod
    def from_config(cls, path: str | Path) -> "QualityConfig":
        """Load a config from YAML/JSON, falling back to env vars and defaults."""
        path = Path(path)
        data: Mapping[str, Any] = {}
        if path.exists():
            text = path.read_text(encoding="utf-8")
            if path.suffix in {".yaml", ".yml"}:
                try:
                    import yaml  # type: ignore

                    loaded = yaml.safe_load(text) or {}
                except ImportError:  # pragma: no cover - optional dependency
                    loaded = _tiny_yaml_load(text)
            else:
                loaded = json.loads(text or "{}")
            section = loaded.get("quality", loaded)
            data = dict(section or {})

        env_prefix = "AGENT_QUALITY_"
        for field in dataclasses.fields(cls):
            env_key = env_prefix + field.name.upper()
            if env_key in os.environ:
                data.setdefault(field.name, os.environ[env_key])

        return cls.from_mapping(data)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "QualityConfig":
        """Build a config from a plain mapping, coercing types where possible."""
        kwargs: dict[str, Any] = {}
        for field in dataclasses.fields(cls):
            if field.name not in data:
                continue
            value = data[field.name]
            if value is None:
                continue
            if field.name in {"db_path", "review_dir", "report_path"}:
                kwargs[field.name] = Path(value)
            elif field.type in {float, "float"} or field.name == "sample_fraction":
                kwargs[field.name] = float(value)
            elif field.name in {"daily_cap", "seed"}:
                kwargs[field.name] = int(value)
            else:
                kwargs[field.name] = value
        cfg = cls(**kwargs)
        if not 0.0 <= cfg.sample_fraction <= 1.0:
            raise ValueError("sample_fraction must be between 0.0 and 1.0")
        if cfg.daily_cap < 1:
            raise ValueError("daily_cap must be >= 1")
        return cfg


# --------------------------------------------------------------------------
# Rubric
# --------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Rubric:
    """The 1-5 scoring rubric and the axes it covers."""

    axes: tuple[str, ...] = ("correctness", "completeness", "instruction_following")
    prompts: Mapping[str, str] = dataclasses.field(
        default_factory=lambda: {
            "correctness": (
                "Is the factual/technical content of the task output correct? "
                "Score 1 for materially wrong, 5 for fully correct with no errors."
            ),
            "completeness": (
                "Does the output cover everything the task asked for, with no "
                "missing deliverables, empty sections, or stubbed work? "
                "Score 1 for mostly absent, 5 for exhaustive."
            ),
            "instruction_following": (
                "Did the output obey explicit constraints (format, scope, tone, "
                "must/should not do)? Score 1 for ignoring instructions, 5 for "
                "exact adherence."
            ),
        }
    )

    def score_to_label(self, score: int) -> str:
        """Map an integer score to a short human label."""
        table = {
            1: "unacceptable",
            2: "poor",
            3: "acceptable",
            4: "good",
            5: "excellent",
        }
        return table.get(int(score), "unknown")

    def clamp(self, score: Any) -> int:
        """Coerce a judge response into the 1-5 rubric range."""
        try:
            value = int(round(float(score)))
        except (TypeError, ValueError):
            return RUBRIC_MIN
        return max(RUBRIC_MIN, min(RUBRIC_MAX, value))


# --------------------------------------------------------------------------
# Score records
# --------------------------------------------------------------------------


@dataclasses.dataclass
class ScoreRecord:
    """A single judged task."""

    task_id: str
    judged_at: dt.datetime
    scores: Mapping[str, int]
    rationale: str = ""
    model: str = ""
    sampled_by: str = "fraction"

    @property
    def overall(self) -> float:
        """Mean of the per-axis scores."""
        values = [int(v) for v in self.scores.values()]
        return statistics.fmean(values) if values else 0.0

    @property
    def minimum(self) -> int:
        """Weakest axis score; used for routing decisions."""
        values = [int(v) for v in self.scores.values()]
        return min(values) if values else RUBRIC_MIN

    @property
    def needs_review(self) -> bool:
        """True when the task scores at or below the review threshold."""
        return self.overall <= REVIEW_THRESHOLD

    def as_row(self) -> tuple:
        """Flatten for SQLite insertion."""
        return (
            self.task_id,
            self.judged_at.isoformat(timespec="seconds"),
            json.dumps(dict(self.scores), sort_keys=True),
            round(self.overall, 3),
            self.minimum,
            1 if self.needs_review else 0,
            self.rationale,
            self.model,
            self.sampled_by,
        )

    @classmethod
   