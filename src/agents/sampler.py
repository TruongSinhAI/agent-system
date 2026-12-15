"""Shadow critique agent.

Once per hour, sample 5 random successful tasks from the last 24h, re-execute
them under a stricter rubric prompt (correctness, completeness, efficiency),
and append a score 1-5 plus a one-line critique to knowledge/critiques/*.jsonl.

The rolling mean score is exposed via ``kb stats`` and rendered by the
dashboard widget in ``src/dashboard/widgets/quality_trend.py`` (sparkline of
the hourly mean score).
"""

from __future__ import annotations

import json
import random
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

CRITIQUE_DIR = Path("knowledge/critiques")
SAMPLE_SIZE = 5
LOOKBACK = timedelta(hours=24)
INTERVAL_SECONDS = 3600

RUBRIC_PROMPT = """You are a strict shadow critic. Re-execute the task below and \
grade the result on three axes: correctness, completeness, efficiency.

Return exactly one line of JSON:
{"score": <1-5>, "critique": "<one line, <=120 chars>"}

Score scale: 1 = wrong/incomplete, 3 = correct but wasteful or partial, \
5 = correct, complete, and efficient.
"""


@dataclass(frozen=True)
class Critique:
    task_id: str
    score: int
    critique: str
    ts: str

    def to_json(self) -> str:
        return json.dumps(
            {"task_id": self.task_id, "score": self.score,
             "critique": self.critique, "ts": self.ts},
            ensure_ascii=False,
        )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def sample_tasks(store, n: int = SAMPLE_SIZE, lookback: timedelta = LOOKBACK) -> list:
    """Sample n random successful tasks from the last `lookback` window."""
    cutoff = _now() - lookback
    pool = [t for t in store.recent(successful=True, since=cutoff) if t.id]
    if not pool:
        return []
    return random.sample(pool, min(n, len(pool)))


def critique_task(task, runner) -> Critique:
    """Re-execute `task` under the strict rubric and parse the 1-5 score."""
    result = runner.execute(task, prompt=RUBRIC_PROMPT)
    try:
        payload = json.loads(result.strip().splitlines()[-1])
        score = max(1, min(5, int(payload["score"])))
        line = str(payload["critique"]).strip().replace("\n", " ")[:120]
    except (ValueError, KeyError, IndexError):
        score, line = 3, "unparseable critique; defaulted to mid-score"
    return Critique(task_id=task.id, score=score, critique=line,
                    ts=_now().isoformat(timespec="seconds"))


def append_critiques(critiques: Sequence[Critique], directory: Path = CRITIQUE_DIR) -> Path:
    """Append critiques to the hourly JSONL shard for their UTC date."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{_now():%Y-%m-%d}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        for c in critiques:
            fh.write(c.to_json() + "\n")
    return path


def run_once(store, runner, directory: Path = CRITIQUE_DIR) -> int:
    critiques = [critique_task(t, runner) for t in sample_tasks(store)]
    if critiques:
        append_critiques(critiques, directory)
    return len(critiques)


def loop(store, runner, directory: Path = CRITIQUE_DIR) -> None:
    """Hourly scheduler entrypoint."""
    while True:
        try:
            run_once(store, runner, directory)
        except Exception:  # keep the loop alive on a bad hour
            pass
        time.sleep(INTERVAL_SECONDS)


# --- rolling mean, consumed by `kb stats` and the dashboard widget ---------

def read_shard(path: Path) -> Iterable[Critique]:
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            yield Critique(rec["task_id"], int(rec["score"]),
                           rec["critique"], rec["ts"])


def hourly_means(directory: Path = CRITIQUE_DIR, hours: int = 24) -> list[tuple[str, float]]:
    """Hourly mean score for the last `hours` hours, oldest first."""
    buckets: dict[str, list[int]] = {}
    for path in sorted(directory.glob("*.jsonl")):
        for c in read_shard(path):
            buckets.setdefault(c.ts[:13], []).append(c.score)
    out = []
    for hour, scores in sorted(buckets.items()):
        out.append((hour, round(statistics.fmean(scores), 2)))
    return out[-hours:]


def rolling_mean(directory: Path = CRITIQUE_DIR, hours: int = 24) -> float | None:
    means = [m for _, m in hourly_means(directory, hours)]
    return round(statistics.fmean(means), 2) if means else None


def stats_line(directory: Path = CRITIQUE_DIR) -> str:
    mean = rolling_mean(directory)
    return "quality: " + (f"{mean:.2f}/5 rolling 24h mean" if mean is not None
                          else "no critiques yet")