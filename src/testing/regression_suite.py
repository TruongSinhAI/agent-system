```python
#!/usr/bin/env python3
"""regression run --from-trace / regen --from-traces

Samples completed tasks from the trace store, replays their inputs against the
current prompt/config in a sandbox, diffs the outputs against the stored
baseline, and fails the run on semantic drift beyond a threshold.

`regen --from-traces` compiles the top N KB entries (ordered by hit_count,
filtered by --min-hit-count) into executable replay tests. Each generated test
replays the stored tool_sequence and params against the current system and
asserts:

  (a) the same tool sequence is chosen,
  (b) duration and tool-call count stay within 1.5x the recorded baseline,
  (c) no retries occurred.

Tests are emitted as tests/regression/test_kb_<id>.py, run in CI nightly, and
on failure an issue is opened linking the KB entry id and the drifted metric.

Usage:
    regression run --from-trace [--days N] [--per-day N] [--threshold F]
                                 [--sandbox DIR] [--out DIR] [--model M]
                                 [--dry-run] [--verbose]

    regression regen --from-traces [--min-hit-count N] [--top N]
                                     [--out DIR] [--run] [--issue-repo R]

Results are written to reports/regression/YYYY-MM-DD.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

DEFAULT_PER_DAY = 20
DEFAULT_DAYS = 1
DEFAULT_THRESHOLD = 0.15
DEFAULT_SEED = 20240101
TRACE_STORE = Path(os.environ.get("TRACE_STORE", ".traces"))
REPORTS_DIR = Path(os.environ.get("REGRESSION_REPORTS", "reports/regression"))
BASELINE_DIR = Path(os.environ.get("REGRESSION_BASELINES", ".baselines"))
SANDBOX_ENTRY = "sandbox_replay.py"
KB_STORE = Path(os.environ.get("KB_STORE", ".kb"))
REGEN_TEST_DIR = Path(os.environ.get("REGEN_TEST_DIR", "tests/regression"))
REPLAY_TOLERANCE = 1.5


# --------------------------------------------------------------------------- #
# semantic diff
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> list[str]:
    return [t for t in text.lower().replace("\r", "").split() if t]


def _ngrams(tokens: Sequence[str], n: int = 3) -> set[tuple[str, ...]]:
    if len(tokens) < n:
        return {tuple(tokens)} if tokens else set()
    return {tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


def _jaccard(a: set[Any], b: set[Any]) -> float:
    if not a and not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def semantic_distance(baseline: str, candidate: str) -> float:
    """Return a 0..1 drift score. 0 == identical, 1 == completely different."""
    if baseline == candidate:
        return 0.0
    b_tokens, c_tokens = _tokenize(baseline), _tokenize(candidate)
    structural = _jaccard(_ngrams(b_tokens), _ngrams(c_tokens))
    length_delta = abs(len(b_tokens) - len(c_tokens)) / max(len(b_tokens), len(c_tokens), 1)
    return round(max(0.0, min(1.0, (1.0 - structural) * 0.85 + length_delta * 0.15)), 4)


# --------------------------------------------------------------------------- #
# trace sampling
# --------------------------------------------------------------------------- #
@dataclass
class TraceRecord:
    task_id: str
    day: str
    input: dict[str, Any]
    prompt_hash: str
    config_hash: str
    baseline_output: str
    baseline_at: str
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return hashlib.sha1(f"{self.task_id}:{self.day}".encode()).hexdigest()[:12]


def iter_trace_files(store: Path, days: int, today: date | None = None) -> Iterator[Path]:
    today = today or date.today()
    for offset in range(days):
        day = today - timedelta(days=offset)
        path = store / f"{day.isoformat()}.jsonl"
        if path.exists():
            yield path


def load_completed_traces(store: Path, days: int, today: date | None = None) -> list[TraceRecord]:
    records: list[TraceRecord] = []
    for path in iter_trace_files(store, days, today):
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("status") != "completed":
                    continue
                records.append(
                    TraceRecord(
                        task_id=str(obj["task_id"]),
                        day=obj.get("day") or path.stem,
                        input=obj.get("input") or {},
                        prompt_hash=obj.get("prompt_hash", ""),
                        config_hash=obj.get("config_hash", ""),
                        baseline_output=obj.get("output", ""),
                        baseline_at=obj.get("completed_at", ""),
                        meta=obj.get("meta") or {},
                    )
                )
    return records


def sample_per_day(records: Iterable[TraceRecord], per_day: int, seed: int) -> list[TraceRecord]:
    by_day: dict[str, list[TraceRecord]] = {}
    for rec in records:
        by_day.setdefault(rec.day, []).append(rec)
    rng = random.Random(seed)
    sampled: list[TraceRecord] = []
    for day in sorted(by_day):
        pool = sorted(by_day[day], key=lambda r: r.task_id)
        if len(pool) > per_day:
            pool = rng.sample(pool, per_day)
        sampled.extend(pool)
    return sampled