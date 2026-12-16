```python
"""Success Distiller — nightly job that turns completed task traces into Knowledge Base entries.

Cron: 0 3 * * *
CLI:  ai-system distill --since 24h --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CRON_SCHEDULE = "0 3 * * *"          # nightly at 03:00
MIN_CLUSTER_SIZE = 3                  # clusters with n >= 3 are emitted
DEFAULT_SINCE = "24h"
KB_NAMESPACE = "success_patterns"


# ---------------------------------------------------------------------------
# Trace extraction
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TaskTrace:
    """A single completed task execution, reduced to the distiller's fields."""

    task_id: str
    task_type: str
    tool_chain: tuple[str, ...]
    input_shape_signature: str
    steps: int
    tokens: int
    duration_ms: int
    retries: int
    self_corrections: int
    completed_at: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "tool_chain": list(self.tool_chain),
            "input_shape_signature": self.input_shape_signature,
            "steps": self.steps,
            "tokens": self.tokens,
            "duration_ms": self.duration_ms,
            "retries": self.retries,
            "self_corrections": self.self_corrections,
            "completed_at": self.completed_at.isoformat(),
        }


def extract_trace(raw: dict[str, Any]) -> TaskTrace:
    """Extract the distiller's fields from a raw completed-task trace record."""
    return TaskTrace(
        task_id=raw["task_id"],
        task_type=raw.get("task_type", "unknown"),
        tool_chain=tuple(raw.get("tool_chain", ())),
        input_shape_signature=_shape_signature(raw.get("input_shape")),
        steps=int(raw.get("steps", 0)),
        tokens=int(raw.get("tokens_consumed", 0)),
        duration_ms=int(raw.get("wall_clock_ms", 0)),
        retries=int(raw.get("retries", 0)),
        self_corrections=int(raw.get("self_corrections", 0)),
        completed_at=_parse_ts(raw["completed_at"]),
    )


def _shape_signature(value: Any) -> str:
    """Structural signature of an input payload: types + container nesting, no values."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{k}:{_shape_signature(v)}" for k, v in sorted(value.items())) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + (_shape_signature(value[0]) if value else "") + "]"
    return type(value).__name__


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value)).replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------

def cluster_key(trace: TaskTrace) -> str:
    """Cluster identity = tool-chain signature (ordered tool names)."""
    return "->".join(trace.tool_chain) if trace.tool_chain else "<no-tools>"


def pattern_signature(cluster_key: str, task_type: str) -> str:
    """Stable dedupe key for kb.store.upsert()."""
    digest = hashlib.sha1(f"{task_type}::{cluster_key}".encode()).hexdigest()[:16]
    return f"ps_{digest}"


def cluster_traces(traces: Sequence[TaskTrace]) -> dict[str, list[TaskTrace]]:
    buckets: dict[str, list[TaskTrace]] = defaultdict(list)
    for trace in traces:
        buckets[cluster_key(trace)].append(trace)
    return buckets


# ---------------------------------------------------------------------------
# Entry construction
# ---------------------------------------------------------------------------

def build_entry(cluster_key: str, group: list[TaskTrace]) -> dict[str, Any]:
    n = len(group)
    task_type = group[0].task_type
    canonical = _canonical_step_sequence(group)
    return {
        "pattern_signature": pattern_signature(cluster_key, task_type),
        "cluster_key": cluster_key,
        "task_type": task_type,
        "canonical_step_sequence": canonical,
        "avg_duration_ms": int(sum(t.duration_ms for t in group) / n),
        "avg_tokens": int(sum(t.tokens for t in group) / n),
        "success_count": n,
        "last_seen": max(t.completed_at for t in group).isoformat(),
    }


def _canonical_step_sequence(group: list[TaskTrace]) -> list[str]:
    """Modal tool-chain, tie-broken by lowest total duration."""
    counts: dict[tuple[str, ...], int] = defaultdict(int)
    durations: dict[tuple[str, ...], int] = defaultdict(int)
    for t in group:
        counts[t.tool_chain] += 1
        durations[t.tool_chain] += t.duration_ms
    best = sorted(counts.items(), key=lambda kv: (-kv[1], durations[kv[0]]))[0][0]
    return list(best)


# ---------------------------------------------------------------------------
# Job
# ---------------------------------------------------------------------------

def distill(
    traces: Iterable[TaskTrace],
    kb: Any,
    *,
    dry_run: bool = False,
    min_cluster_size: int = MIN_CLUSTER_SIZE,
) -> list[dict[str, Any]]:
    """Cluster the day's traces and upsert one KB entry per qualifying cluster."""
    emitted: list[dict[str, Any]] = []
    for key, group in cluster_traces(traces).items():
        if len(group) < min_cluster_size:
            continue
        entry = build_entry(key, group)
        emitted.append(entry)
        if not dry_run:
            # dedupe on pattern_signature: re-runs update the existing entry
            kb.store.upsert(entry, key=entry["pattern_signature"], namespace=KB_NAMESPACE)
    return emitted


def run(cron: str = CRON_SCHEDULE, *, since: str = DEFAULT_SINCE, dry_run: bool = False) -> int:
    """Nightly entrypoint: pull the window's completed traces, distill, report."""
    from ai_system.traces import trace_store  # local import keeps CLI import cheap

    kb = _load_kb()
    window = parse_since(since)
    traces = [
        extract_trace(raw)
        for raw in trace_store.completed_since(datetime.now(timezone.utc) - window)
    ]
    entries = distill(traces, kb, dry_run=dry_run)
    print(
        json.dumps(
            {
                "cron": cron,
                "since": since,
                "dry_run": dry_run,
                "traces_scanned": len(traces),
                "clusters_emitted": len(entries),
                "entries": entries if dry_run else None,
            },
            indent=2,
        )
    )
    return len(entries)


def parse_since(spec: str) -> timedelta:
    unit = spec[-1].lower()
    amount = int(spec[:-1])
    return timedelta(hours=amount) if unit == "h" else timedelta(days=amount)


def _load_kb() -> Any:
    from ai_system.kb import kb

    return kb


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ai-system distill")
    parser.add_argument("--since", default=DEFAULT_SINCE, help="lookback window, e.g. 24h")
    parser.add_argument("--dry-run", action="store_true", help="emit entries without writing")
    args = parser.parse_args(argv)
    return run(since=args.since, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
```