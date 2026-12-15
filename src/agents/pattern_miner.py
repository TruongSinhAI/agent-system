```python
"""Weekly PatternMiner agent.

Clusters the trailing window of successful task records by ``intent_signature``
and promotes any cluster that is large enough to be considered a repeatable
pattern into a first-class knowledge artifact.

Usage::

    python -m src.agents.pattern_miner --window 7d

Side effects:
  * writes one markdown knowledge file per promoted cluster under
    ``knowledge/playbooks/``
  * appends a human-readable digest to ``reports/weekly_digest.md``
  * registers/refreshes the weekly cron entry (``0 6 * * 1``) in the
    existing scheduler config

Only successful records participate: failures carry no trustworthy
plan_sequence or cost signal and would bias both the modal plan and the
median latency/token figures.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]

RECORDS_PATH = REPO_ROOT / "data" / "task_records.jsonl"
PLAYBOOKS_DIR = REPO_ROOT / "knowledge" / "playbooks"
DIGEST_PATH = REPO_ROOT / "reports" / "weekly_digest.md"
SCHEDULER_CONFIG = REPO_ROOT / "config" / "scheduler.yaml"

MIN_CLUSTER_COUNT = 10
TOP_INTENTS_IN_DIGEST = 5

WINDOW_ALIASES = {
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "14d": timedelta(days=14),
    "30d": timedelta(days=30),
}

CRON_EXPRESSION = "0 6 * * 1"
SCHEDULE_JOB_NAME = "pattern_miner.weekly"


# --------------------------------------------------------------------------
# Window parsing
# --------------------------------------------------------------------------


def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as ``7d`` / ``12h`` into a timedelta."""
    spec = (spec or "").strip().lower()
    if spec in WINDOW_ALIASES:
        return WINDOW_ALIASES[spec]
    if len(spec) >= 2 and spec[-1] in "dhmw":
        try:
            amount = int(spec[:-1])
        except ValueError as exc:  # pragma: no cover - defensive
            raise ValueError(f"unparseable window: {spec!r}") from exc
        unit = {"d": "days", "h": "hours", "w": "weeks", "m": "minutes"}[spec[-1]]
        return timedelta(**{unit: amount})
    raise ValueError(f"unparseable window: {spec!r} (expected e.g. '7d')")


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskRecord:
    intent_signature: str
    plan_sequence: tuple[str, ...]
    latency_ms: float
    token_cost: int
    latent_quality: float
    ts: datetime
    success: bool
    task_id: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "TaskRecord":
        plan = raw.get("plan_sequence") or []
        return cls(
            intent_signature=str(raw.get("intent_signature") or "unknown"),
            plan_sequence=tuple(str(step) for step in plan),
            latency_ms=float(raw.get("latency_ms") or 0.0),
            token_cost=int(raw.get("token_cost") or 0),
            latent_quality=float(raw.get("latent_quality") or 0.0),
            ts=_parse_ts(raw.get("timestamp") or raw.get("ts")),
            success=bool(raw.get("success")),
            task_id=str(raw.get("task_id") or ""),
        )


def _parse_ts(value) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def load_records(path: Path, since: datetime) -> Iterator[TaskRecord]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            record = TaskRecord.from_dict(raw)
            if record.ts >= since and record.success:
                yield record


# --------------------------------------------------------------------------
# Statistics helpers
# --------------------------------------------------------------------------


def modal(values: Sequence[Sequence]) -> Sequence:
    """Most common element of a sequence-of-sequences, ties broken by count."""
    if not values:
        return ()
    counts = Counter(tuple(v) for v in values)
    return max(counts.items(), key=lambda kv: (kv[1], len(kv[0])))[0]


def median(values: Sequence[float]) -> float:
    return statistics.median(values) if values else 0.0


# --------------------------------------------------------------------------
# Clustering + promotion
# --------------------------------------------------------------------------


@dataclass
class Cluster:
    intent_signature: str
    records: list[TaskRecord] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.records)

    @property
    def plan_sequence(self) -> tuple[str, ...]:
        return modal([r.plan_sequence for r in self.records])

    @property
    def median_latency_ms(self) -> float:
        return median([r.latency_ms for r in self.records])

    @property
    def median_token_cost(self) -> float:
        return median([r.token_cost for r in self.records])

    @property
    def mean_latent_quality(self) -> float:
        return statistics.fmean(r.latent_quality for r in self.records) if self.records else 0.0

    def heuristic(self) -> str:
        steps = " -> ".join(self.plan_sequence) or "<no plan>"
        return (
            f"For