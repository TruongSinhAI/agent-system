```python
"""Near-miss detector and weekly warning-type reporter.

A "near miss" is a task that reported success but exhibited a soft warning:
  - empty_result      : a tool returned an empty result
  - fallback_path     : a fallback code path was taken
  - retry             : a step was retried
  - validation_skipped: output validation was skipped

Events are appended to logs/near_misses.jsonl as JSON lines with
task_id, warning_type, and step index. A weekly job surfaces the top three
warning types by frequency.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Literal

WARNING_TYPES = (
    "empty_result",
    "fallback_path",
    "retry",
    "validation_skipped",
)

WarningType = Literal["empty_result", "fallback_path", "retry", "validation_skipped"]

LOG_DIR = Path(os.environ.get("NEAR_MISS_LOG_DIR", "logs"))
LOG_PATH = LOG_DIR / "near_misses.jsonl"


class NearMissDetector:
    """Records soft-warning events for a single task run."""

    def __init__(self, task_id: str, path: Path | str = LOG_PATH) -> None:
        self.task_id = task_id
        self.path = Path(path)
        self.events: list[dict] = []

    def record(self, warning_type: WarningType, step_index: int) -> None:
        if warning_type not in WARNING_TYPES:
            raise ValueError(f"unknown warning_type: {warning_type!r}")
        event = {
            "task_id": self.task_id,
            "warning_type": warning_type,
            "step_index": step_index,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self.events.append(event)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")

    # --- convenience wrappers for the four soft-warning conditions ---

    def empty_result(self, step_index: int) -> None:
        self.record("empty_result", step_index)

    def fallback_path(self, step_index: int) -> None:
        self.record("fallback_path", step_index)

    def retry(self, step_index: int) -> None:
        self.record("retry", step_index)

    def validation_skipped(self, step_index: int) -> None:
        self.record("validation_skipped", step_index)


def iter_events(path: Path | str = LOG_PATH) -> Iterator[dict]:
    p = Path(path)
    if not p.exists():
        return
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def top_warning_types(
    events: Iterable[dict], top_n: int = 3
) -> list[tuple[str, int]]:
    counts = Counter(e["warning_type"] for e in events if "warning_type" in e)
    return counts.most_common(top_n)


def weekly_report(
    path: Path | str = LOG_PATH,
    now: datetime | None = None,
    top_n: int = 3,
) -> str:
    """Surface the top three warning types by frequency for the last 7 days."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)
    recent = [
        e
        for e in iter_events(path)
        if _within_window(e, cutoff, now)
    ]
    ranked = top_warning_types(recent, top_n)
    lines = [f"Near-miss report {cutoff.date()} .. {now.date()}"]
    if not ranked:
        lines.append("  (no near-miss events)")
    for rank, (warning_type, count) in enumerate(ranked, start=1):
        lines.append(f"  {rank}. {warning_type}: {count}")
    return "\n".join(lines)


def _within_window(event: dict, cutoff: datetime, now: datetime) -> bool:
    ts = event.get("ts")
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return cutoff <= dt <= now


if __name__ == "__main__":
    print(weekly_report())
```