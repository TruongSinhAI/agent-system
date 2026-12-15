```python
"""Knowledge distillation and post-task capture for successful task traces.

Runs at the end of each day: the top-N highest-value successful task traces are
converted into reusable knowledge entries and appended to
``knowledge/entries.jsonl``.

An entry is only promoted once the same task signature has been solved at least
``min_count`` times (default 3), so only repeatedly-solved tasks become entries.

In addition, every completed task is captured immediately by
``KnowledgeCollector.capture``: a flat record of
{task_type, prompt_hash, tool_calls_used, latency_ms, token_count,
retry_count, final_answer_summary} is appended to the same store and indexed by
``task_type``.  ``KnowledgeCollector.backfill`` replays the last 7 days of run
logs through that hook so a fresh (0-entry) store starts with real data instead
of waiting for future runs.
"""

import hashlib
import json
import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

KNOWLEDGE_DIR = "knowledge"
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")
RUN_LOG_DIR = os.path.join("logs", "runs")
BACKFILL_DAYS = 7
SUMMARY_LIMIT = 240


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_args(arguments: Any) -> str:
    try:
        blob = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        blob = repr(arguments)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _prompt_hash(prompt: Any) -> str:
    return hashlib.sha256(str(prompt or "").encode("utf-8")).hexdigest()[:16]


def _summarize(answer: Any, limit: int = SUMMARY_LIMIT) -> str:
    text = " ".join(str(answer or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def _tool_calls(trace: Dict[str, Any]) -> List[str]:
    sequence = trace.get("tool_sequence") or trace.get("tool_calls") or []
    return [str(t) for t in sequence]


def _signature(task: Dict[str, Any]) -> str:
    name = task.get("name") or task.get("task_signature") or "unknown"
    return str(name)


def _steps(trace: Dict[str, Any]) -> List[str]:
    return [str(s) for s in trace.get("tool_sequence", [])]


def _date_from_name(name: str) -> Optional[date]:
    stem = os.path.splitext(name)[0]
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(stem, fmt).date()
        except ValueError:
            continue
    return None


def _recent_run_logs(directory: str, days: int) -> List[str]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date()
    if not os.path.isdir(directory):
        return []
    paths = []
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".jsonl"):
