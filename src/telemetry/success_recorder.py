```python
"""Success-trace recorder.

Captures a structured JSON episode for every completed task and appends it to
`knowledge/episodes/YYYY-MM-DD.jsonl`. Wired into the task executor's
`on_success` hook so successful runs are recorded with the same fidelity as
failures.

Episode schema:
    task_id, timestamp, task_type, prompt_hash, tools_used[], steps,
    duration_ms, token_cost, output_checksum, reusable_pattern
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

EPISODE_DIR = Path("knowledge/episodes")
RUN_LOG_DIR = Path("knowledge/run_logs")
BACKFILL_DAYS = 7


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _episode_path(day: datetime) -> Path:
    return EPISODE_DIR / f"{day.strftime('%Y-%m-%d')}.jsonl"


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _output_checksum(output: Any) -> str:
    payload = json.dumps(output, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


@dataclass
class Episode:
    task_id: str
    timestamp: str
    task_type: str
    prompt_hash: str
    tools_used: list[str] = field(default_factory=list)
    steps: int = 0
    duration_ms: int = 0
    token_cost: int = 0
    output_checksum: str = ""
    reusable_pattern: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def infer_reusable_pattern(task_type: str, steps: int, tools_used: Sequence[str]) -> bool:
    """Heuristic: multi-tool, multi-step runs are worth promoting to the pattern library."""
    return steps >= 3 and len(set(tools_used)) >= 2


class SuccessTraceRecorder:
    """Appends one JSON episode per completed task."""

    def __init__(self, episode_dir: Path = EPISODE_DIR) -> None:
        self.episode_dir = episode_dir

    def record(
        self,
        *,
        task_id: str,
        task_type: str,
        prompt: str,
        tools_used: Iterable[str],
        steps: int,
        duration_ms: int,
        token_cost: int,
        output: Any,
        timestamp: datetime | None = None,
    ) -> Episode:
        ts = timestamp or _utc_now()
        tools = list(dict.fromkeys(tools_used))
        episode = Episode(
            task_id=task_id,
            timestamp=ts.isoformat(),
            task_type=task_type,
            prompt_hash=_prompt_hash(prompt),
            tools_used=tools,
            steps=steps,
            duration_ms=duration_ms,
            token_cost=token_cost,
            output_checksum=_output_checksum(output),
            reusable_pattern=infer_reusable_pattern(task_type, steps, tools),
        )
        self.append(episode, day=ts)
        return episode

    def append(self, episode: Episode, *, day: datetime | None = None) -> Path:
        day = day or datetime.fromisoformat(episode.timestamp)
        self.episode_dir.mkdir(parents=True, exist_ok=True)
        path = _episode_path(day)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(episode.to_json() + "\n")
        return path


def make_on_success_hook(recorder: SuccessTraceRecorder) -> Callable[[dict], Episode]:
    """Executor hook: same fidelity as the failure handler, success path only."""

    def on_success(result: dict) -> Episode:
        return recorder.record(
            task_id=result["task_id"],
            task_type=result["task_type"],
            prompt=result["prompt"],
            tools_used=result.get("tools_used", []),
            steps=result.get("steps", 0),
            duration_ms=result.get("duration_ms", 0),
            token_cost=result.get("token_cost", 0),
            output=result.get("output"),
        )

    return on_success


def wire(executor, recorder: SuccessTraceRecorder) -> None:
    """Attach the recorder to the executor's success hook, leaving on_failure intact."""
    executor.hooks["on_success"] = make_on_success_hook(recorder)


def backfill(days: int = BACKFILL_DAYS, log_dir: Path = RUN_LOG_DIR) -> int:
    """Reconstruct episodes from run logs for the last `days` days."""
    recorder = SuccessTraceRecorder()
    cutoff = _utc_now() - timedelta(days=days)
    written = 0

    for path in sorted(log_dir.glob("*.log")):
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        if mtime < cutoff:
            continue
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    run = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if run.get("status") != "success":
                    continue
                ts = datetime.fromisoformat(run["timestamp"])
                if ts < cutoff:
                    continue
                recorder.record(
                    task_id=run["task_id"],
                    task_type=run["task_type"],
                    prompt=run.get("prompt", ""),
                    tools_used=run.get("tools_used", []),
                    steps=run.get("steps", 0),
                    duration_ms=run.get("duration_ms", 0),
                    token_cost=run.get("token_cost", 0),
                    output=run.get("output"),
                    timestamp=ts,
                )
                written += 1

    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Success-trace recorder")
    parser.add_argument(
        "--backfill",
        action="store_true",
        help=f"Reconstruct episodes from the last {BACKFILL_DAYS} days of run logs",
    )
    parser.add_argument("--days", type=int, default=BACKFILL_DAYS)
    args = parser.parse_args(argv)

    if args.backfill:
        count = backfill(days=args.days)
        print(f"backfilled {count} episodes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```