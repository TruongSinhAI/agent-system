"""Automatic end-of-day knowledge capture pipeline.

Reads the day's task log, converts every successful task into a structured
knowledge entry, deduplicates by normalized task signature, and writes:

  src/knowledge/entries.jsonl  -- one JSON object per unique task signature
  src/knowledge/index.json     -- {task_signature: [entry_id, ...]}

Entry schema:
  {id, task_signature, tool_sequence, params, duration_ms, tokens,
   outcome, created_at, tags[], seen_count, last_used}
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

KNOWLEDGE_DIR = os.path.join("src", "knowledge")
ENTRIES_PATH = os.path.join(KNOWLEDGE_DIR, "entries.jsonl")
INDEX_PATH = os.path.join(KNOWLEDGE_DIR, "index.json")

SUCCESS_OUTCOMES = {"success", "ok", "completed", "done"}


def normalize_prompt(prompt: str) -> str:
    """Lowercase, collapse whitespace, strip volatile tokens."""
    text = " ".join(prompt.split()).lower()
    for token in ("0x", "http://", "https://"):
        text = text.replace(token, "")
    return " ".join(text.split())


def task_signature(prompt: str) -> str:
    return hashlib.sha256(normalize_prompt(prompt).encode("utf-8")).hexdigest()[:16]


def entry_id(signature: str, created_at: str) -> str:
    return "ke_" + hashlib.sha256(f"{signature}:{created_at}".encode()).hexdigest()[:12]


def build_entry(task: Dict[str, Any], now: str) -> Dict[str, Any]:
    sig = task_signature(task["prompt"])
    return {
        "id": entry_id(sig, now),
        "task_signature": sig,
        "tool_sequence": list(task.get("tool_sequence", [])),
        "params": task.get("params", {}),
        "duration_ms": int(task.get("duration_ms", 0)),
        "tokens": int(task.get("tokens", 0)),
        "outcome": task.get("outcome", "unknown"),
        "created_at": now,
        "tags": sorted(set(task.get("tags", []))),
        "seen_count": 1,
        "last_used": now,
    }


def merge(existing: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Collapse a repeated task type into the existing entry."""
    existing["seen_count"] += 1
    existing["last_used"] = incoming["last_used"]
    existing["duration_ms"] += incoming["duration_ms"]
    existing["tokens"] += incoming["tokens"]
    existing["tool_sequence"] = existing["tool_sequence"] or incoming["tool_sequence"]
    existing["tags"] = sorted(set(existing["tags"]) | set(incoming["tags"]))
    return existing


def capture(tasks: Iterable[Dict[str, Any]], now: Optional[str] = None) -> Dict[str, List[str]]:
    now = now or datetime.now(timezone.utc).isoformat()
    by_signature: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    for task in tasks:
        if str(task.get("outcome", "")).lower() not in SUCCESS_OUTCOMES:
            continue
        entry = build_entry(task, now)
        sig = entry["task_signature"]
        if sig in by_signature:
            by_signature[sig] = merge(by_signature[sig], entry)
        else:
            by_signature[sig] = entry

    os.makedirs(KNOWLEDGE_DIR, exist_ok=True)
    with open(ENTRIES_PATH, "w", encoding="utf-8") as fh:
        for entry in by_signature.values():
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    index = {sig: [e["id"]] for sig, e in by_signature.items()}
    with open(INDEX_PATH, "w", encoding="utf-8") as fh:
        json.dump(index, fh, indent=2, sort_keys=True)

    return index


if __name__ == "__main__":
    with open("src/tasks/today.json", encoding="utf-8") as fh:
        print(len(capture(json.load(fh))), "signatures captured")