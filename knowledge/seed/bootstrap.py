```python
"""kb.bootstrap — auto-ingest completed tasks into the knowledge base.

Run as a post-task hook. Every completed task's (input, tool-call sequence,
output, duration) tuple is normalized into a KB entry:

    {task_hash, intent, tool_sequence, params_schema, duration_ms,
     token_cost, created_at}

Dedupe is on task_hash; when a hash is seen again the lowest-cost variant is
kept as canonical. The KB currently holds 0 entries, so bootstrapping seeds it
from the 1056 existing tasks rather than waiting for manual curation.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

KB_PATH = "kb/entries.jsonl"
TASKS_PATH = "tasks/completed.jsonl"


@dataclass
class KBEntry:
    task_hash: str
    intent: str
    tool_sequence: List[str]
    params_schema: Dict[str, Any]
    duration_ms: int
    token_cost: int
    created_at: str


def _stable(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def compute_task_hash(task: Dict[str, Any]) -> str:
    """Hash the normalized (input, tool-call sequence, output, duration) tuple."""
    payload = {
        "input": task.get("input"),
        "tool_sequence": [c.get("tool") for c in task.get("tool_calls", [])],
        "output": task.get("output"),
        "duration_ms": task.get("duration_ms"),
    }
    return hashlib.sha256(_stable(payload).encode()).hexdigest()[:16]


def extract_intent(task: Dict[str, Any]) -> str:
    text = str(task.get("input", "")).strip()
    return text[:120] if text else "unspecified"


def extract_params_schema(tool_calls: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    schema: Dict[str, Any] = {}
    for call in tool_calls:
        tool = call.get("tool", "unknown")
        schema[tool] = sorted((call.get("params") or {}).keys())
    return schema


def normalize_task(task: Dict[str, Any], created_at: str) -> KBEntry:
    tool_calls = task.get("tool_calls", []) or []
    return KBEntry(
        task_hash=compute_task_hash(task),
        intent=extract_intent(task),
        tool_sequence=[c.get("tool", "unknown") for c in tool_calls],
        params_schema=extract_params_schema(tool_calls),
        duration_ms=int(task.get("duration_ms", 0)),
        token_cost=int(task.get("token_cost", 0)),
        created_at=created_at,
    )


def ingest(entries: Iterable[KBEntry], existing: Dict[str, KBEntry]) -> Dict[str, int]:
    """Merge entries into the index, keeping the lowest-cost variant per hash."""
    stats = {"ingested": 0, "replaced": 0, "skipped": 0}
    for entry in entries:
        current = existing.get(entry.task_hash)
        if current is None:
            existing[entry.task_hash] = entry
            stats["ingested"] += 1
        elif entry.token_cost < current.token_cost:
            existing[entry.task_hash] = entry
            stats["replaced"] += 1
        else:
            stats["skipped"] += 1
    return stats


def load_existing(path: str = KB_PATH) -> Dict[str, KBEntry]:
    index: Dict[str, KBEntry] = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                raw = json.loads(line)
                index[raw["task_hash"]] = KBEntry(**raw)
    except FileNotFoundError:
        pass
    return index


def write_index(index: Dict[str, KBEntry], path: str = KB_PATH) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        for entry in index.values():
            fh.write(json.dumps(asdict(entry), sort_keys=True) + "\n")


def bootstrap(tasks_path: str = TASKS_PATH, kb_path: str = KB_PATH) -> Dict[str, int]:
    """Ingest every completed task. Idempotent: re-running only replaces
    hashes whose cost dropped."""
    index = load_existing(kb_path)
    entries: List[KBEntry] = []
    with open(tasks_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                entries.append(normalize_task(json.loads(line), created_at="today"))
    stats = ingest(entries, index)
    write_index(index, kb_path)
    stats["total"] = len(index)
    return stats


def post_task_hook(task: Dict[str, Any], kb_path: str = KB_PATH) -> KBEntry:
    """Hook invoked after each task completes."""
    index = load_existing(kb_path)
    entry = normalize_task(task, created_at="today")
    ingest([entry], index)
    write_index(index, kb_path)
    return entry


if __name__ == "__main__":
    print(bootstrap())
```