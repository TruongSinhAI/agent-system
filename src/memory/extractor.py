```python
"""knowledge/base.jsonl lesson extractor.

Post-task hook: after every task completes, run a cheap heuristic pass
(no LLM call) over the task record. If the task looks 'noteworthy' -- it
retried, took a fallback path, used an unusual argument shape, or ran
longer than 2x the p95 duration for its task type -- a compact summary is
written as a KB entry and appended to knowledge/base.jsonl with
`source_task_id` for traceability.

CLI:
    kb extract --since 24h --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

KB_PATH = Path(os.environ.get("KB_PATH", "knowledge/base.jsonl"))
DURATION_MULTIPLIER = 2.0
MIN_SAMPLES_FOR_P95 = 5
MAX_SUMMARY_CHARS = 400

RETRY_MARKERS = ("retry", "retried", "attempt_2", "attempt_3")
FALLBACK_MARKERS = ("fallback", "degraded", "secondary_path", "backup_provider")


# --------------------------------------------------------------------------- #
# duration baselines
# --------------------------------------------------------------------------- #
def p95(durations: Sequence[float]) -> float | None:
    """95th percentile of `durations`, or None if too few samples."""
    if len(durations) < MIN_SAMPLES_FOR_P95:
        return None
    ordered = sorted(durations)
    idx = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return ordered[idx]


def is_slow(task_type: str, duration_s: float, history: Mapping[str, list[float]]) -> bool:
    baseline = p95(history.get(task_type, []))
    if baseline is None or baseline <= 0:
        return False
    return duration_s > DURATION_MULTIPLIER * baseline


# --------------------------------------------------------------------------- #
# heuristics
# --------------------------------------------------------------------------- #
def _flags_from_text(record: Mapping[str, Any]) -> set[str]:
    blob = json.dumps(
        {
            "events": record.get("events", []),
            "log": record.get("log", ""),
            "status": record.get("status", ""),
        },
        default=str,
    ).lower()
    flags: set[str] = set()
    if any(m in blob for m in RETRY_MARKERS):
        flags.add("retry")
    if any(m in blob for m in FALLBACK_MARKERS):
        flags.add("fallback")
    return flags


def unusual_argument_shape(record: Mapping[str, Any]) -> bool:
    """Heuristic: argument shape deviates from the task type's common shape."""
    args = record.get("args") or {}
    if not isinstance(args, Mapping):
        return True
    profile = (record.get("arg_shape_profile") or {}).get(record.get("task_type", ""))
    if not profile:
        return False
    keys = set(args)
    expected = set(profile.get("keys", []))
    if keys != expected:
        return True
    for key, value in args.items():
        expected_type = (profile.get("types") or {}).get(key)
        if expected_type and not isinstance(value, expected_type):
            return True
    return False


@dataclass
class Lesson:
    task_id: str
    task_type: str
    flags: list[str]
    summary: str
    duration_s: float
    created_at: float = field(default_factory=time.time)

    def to_entry(self) -> dict[str, Any]:
        return {
            "kind": "lesson",
            "source_task_id": self.task_id,
            "task_type": self.task_type,
            "flags": self.flags,
            "summary": self.summary,
            "duration_s": self.duration_s,
            "created_at": self.created_at,
            "extractor": "heuristic-v1",
        }


def summarize(record: Mapping[str, Any], flags: Iterable[str]) -> str:
    flag_list = ", ".join(sorted(flags))
    task_type = record.get("task_type", "unknown")
    task_id = record.get("task_id", "?")
    detail = (record.get("summary") or record.get("log") or "").strip().replace("\n", " ")
    text = f"[{flag_list}] {task_type} task {task_id}: {detail}"
    return text[:MAX_SUMMARY_CHARS]


def evaluate(
    record: Mapping[str, Any],
    history: Mapping[str, list[float]],
) -> Lesson | None:
    flags = _flags_from_text(record)
    if unusual_argument_shape(record):
        flags.add("unusual_args")
    duration_s = float(record.get("duration_s") or 0.0)
    if is_slow(record.get("task_type", ""), duration_s, history):
        flags.add("slow>p95x2")
    if not flags:
        return None
    return Lesson(
        task_id=str(record.get("task_id")),
        task_type=str(record.get("task_type", "unknown")),
        flags=sorted(flags),
        summary=summarize(record, flags),
        duration_s=duration_s,
    )


# --------------------------------------------------------------------------- #
# store
# --------------------------------------------------------------------------- #
def read_tasks(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def build_history(tasks: Iterable[Mapping[str, Any]]) -> dict[str, list[float]]:
    history: dict[str, list[float]] = {}
    for task in tasks:
        d = task.get("duration_s")
        if isinstance(d, (int, float)):
            history.setdefault(str(task.get("task_type", "unknown")), []).append(float(d))
    return history


def existing_source_ids(kb_path: Path) -> set[str]:
    ids: set[str] = set()
    for entry in read_tasks(kb_path):
        sid = entry.get("source_task_id")
        if sid:
            ids.add(str(sid))
    return ids


def append_entries(kb_path: Path, lessons: Sequence[Lesson]) -> int:
    if not lessons:
        return 0
    kb_path.parent.mkdir(parents=True, exist_ok=True)
    with kb_path.open("a") as fh:
        for lesson in lessons:
            fh.write(json.dumps(lesson.to_entry(), ensure_ascii=False) + "\n")
    return len(lessons)


# --------------------------------------------------------------------------- #
# post-task hook
# --------------------------------------------------------------------------- #
def on_task_complete(
    record: Mapping[str, Any],
    kb_path: Path = KB_PATH,
    tasks_path: Path | None = None,
) -> Lesson | None:
    """Called by the task runner after every task. Cheap: no LLM call."""
    tasks = list(read_tasks(tasks_path or Path("tasks.jsonl")))
    history = build_history(tasks)
    lesson = evaluate(record, history)
    if lesson is None:
        return None
    if lesson.task_id in existing_source_ids(kb_path):
        return None
    append_entries(kb_path, [lesson])
    return lesson


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_since(value: str) -> float:
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    unit = value[-1].lower()
    if unit not in units:
        raise argparse.ArgumentTypeError(f"bad --since {value!r}; use e.g. 24h")
    return float(value[:-1]) * units[unit]


def cmd_extract(args: argparse.Namespace) -> int:
    cutoff = time.time() - args.since
    tasks = [t for t in read_tasks(Path(args.tasks)) if float(t.get("ts") or 0) >= cutoff]
    history = build_history(tasks)
    seen = existing_source_ids(Path(args.kb))
    lessons = []
    for task in tasks:
        lesson = evaluate(task, history)
        if lesson and lesson.task_id not in seen:
            lessons.append