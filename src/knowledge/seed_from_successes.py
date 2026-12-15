```python
"""knowledge_backfill.py — nightly knowledge backfill job.

Converts successful task traces into normalized knowledge base entries and
seeds the (currently empty, 0 entries) knowledge base with the highest-frequency
signatures so future tasks begin with retrieval instead of cold-start reasoning.
"""

import json
import os
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List

KB_PATH = "knowledge/entries.jsonl"
TRACE_WINDOW = 1290          # last 1290 tasks
SEED_TOP_N = 200             # seed KB with top 200 highest-frequency signatures
SCHEDULE = "nightly"         # 02:00 local
ENTRY_FIELDS = (
    "id",
    "signature",
    "intent",
    "tool_sequence",
    "avg_latency_ms",
    "avg_tokens",
    "success_count",
    "last_used",
)


def extract_trace_fields(trace: Dict[str, Any]) -> Dict[str, Any]:
    """Pull the five backfill fields out of a raw task trace."""
    return {
        "task_signature": trace.get("task_signature"),
        "tool_call_sequence": [c.get("tool") for c in trace.get("tool_calls", [])],
        "durations": [c.get("duration_ms", 0) for c in trace.get("tool_calls", [])],
        "token_cost": trace.get("token_cost", 0),
        "output_validation": trace.get("output_validation", {}),
    }


def normalize(signature: str, traces: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Collapse per-task traces for one signature into a KB entry."""
    rows = list(traces)
    n = len(rows) or 1
    latencies = [d for r in rows for d in r["durations"]] or [0]
    return {
        "id": f"kb:{signature}",
        "signature": signature,
        "intent": rows[0].get("intent", "") if rows else "",
        "tool_sequence": rows[0]["tool_call_sequence"] if rows else [],
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2),
        "avg_tokens": round(sum(r["token_cost"] for r in rows) / n, 2),
        "success_count": sum(1 for r in rows if r["output_validation"].get("passed")),
        "last_used": max((r.get("ts", "") for r in rows), default=""),
    }


def run() -> None:
    traces = [
        extract_trace_fields(t)
        for t in load_recent_traces(TRACE_WINDOW)
        if t.get("status") == "success"
    ]

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in traces:
        grouped.setdefault(row["task_signature"], []).append(row)

    ranked = sorted(grouped, key=lambda s: (-len(grouped[s]), s))[:SEED_TOP_N]

    entries = [normalize(sig, grouped[sig]) for sig in ranked]
    write_entries(KB_PATH, entries)


def load_recent_traces(limit: int) -> List[Dict[str, Any]]:
    raise NotImplementedError


def write_entries(path: str, entries: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for entry in entries:
            fh.write(json.dumps({k: entry[k] for k in ENTRY_FIELDS}) + "\n")


if __name__ == "__main__":
    run()
```