```python
"""Trace recorder for completed tasks.

Appends one JSON line per completed task to ``traces/YYYY-MM-DD.jsonl`` and
exposes a ``traces summarize --since 7d`` CLI.

Wiring: the recorder subscribes to the existing task-completion hook via
``register()`` (see ``TASK_COMPLETION_HOOKS``), so no new call sites are
required anywhere in the task runner.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

TRACE_DIR = Path(os.environ.get("TRACE_DIR", "traces"))
TRACE_FIELDS = (
    "task_id",
    "ts",
    "task_type",
    "steps",
    "tools",
    "tokens",
    "latency_ms",
    "retry_count",
    "cache_hit",
)

# --------------------------------------------------------------------------
# Hook registry (existing task-completion hook; names are stable)
# --------------------------------------------------------------------------

TASK_COMPLETION_HOOKS: List[Callable[[Mapping[str, Any]], None]] = []


def register_completion_hook(fn: Callable[[Mapping[str, Any]], None]) -> None:
    """Add a callback to the existing task-completion hook."""
    TASK_COMPLETION_HOOKS.append(fn)


def fire_task_completed(event: Mapping[str, Any]) -> None:
    """Existing runner entry point; fans out to all registered callbacks."""
    for hook in list(TASK_COMPLETION_HOOKS):
        try:
            hook(event)
        except Exception:  # never let tracing break a task
            pass


# --------------------------------------------------------------------------
# Recorder
# --------------------------------------------------------------------------


@dataclass
class TraceRecorder:
    trace_dir: Path = TRACE_DIR
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def path_for(self, when: Optional[datetime] = None) -> Path:
        when = when or datetime.now(timezone.utc)
        return self.trace_dir / f"{when:%Y-%m-%d}.jsonl"

    def record(self, event: Mapping[str, Any]) -> Path:
        ts = event.get("ts") or datetime.now(timezone.utc).isoformat()
        day = str(ts)[:10]
        row = {k: event.get(k) for k in TRACE_FIELDS}
        row["steps"] = list(event.get("steps") or [])
        row["tools"] = list(event.get("tools") or [])
        path = self.trace_dir / f"{day}.jsonl"
        with self._lock:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n")
        return path

    # hook signature: single event mapping
    def as_hook(self) -> Callable[[Mapping[str, Any]], None]:
        return lambda event: self.record(event)


recorder = TraceRecorder()
register_completion_hook(recorder.as_hook())


# --------------------------------------------------------------------------
# Reading traces back
# --------------------------------------------------------------------------

_SINCE_RE = re.compile(r"^(\d+)([smhdw])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_since(spec: str, now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    m = _SINCE_RE.match(spec.strip())
    if not m:
        raise ValueError(f"bad --since value: {spec!r} (use e.g. 7d, 30h, 500m)")
    return now - timedelta(seconds=int(m.group(1)) * _UNIT_SECONDS[m.group(2)])


def iter_traces(trace_dir: Path, since: datetime) -> Iterable[Dict[str, Any]]:
    for path in sorted(trace_dir.glob("*.jsonl")):
        if path.stem < since.strftime("%Y-%m-%d"):
            continue
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = str(row.get("ts", ""))
                if ts and ts[:10] < since.strftime("%Y-%m-%d"):
                    continue
                yield row


def percentile(values: Sequence[float], p: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    k = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return float(s[k])


def summarize(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    by_type: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "lat": [], "retries": 0, "seq": Counter(), "tokens": 0}
    )
    for row in rows:
        bucket = by_type[str(row.get("task_type", "unknown"))]
        bucket["count"] += 1
        bucket["lat"].append(float(row.get("latency_ms") or 0))
        bucket["retries"] += int(row.get("retry_count") or 0)
        bucket["tokens"] += int(row.get("tokens") or 0)
        bucket["seq"][tuple(row.get("tools") or [])] += 1

    out: Dict[str, Any] = {}
    for task_type, b in by_type.items():
        out[task_type] = {
            "count": b["count"],
            "p50_ms": percentile(b["lat"], 0.50),
            "p95_ms": percentile(b["lat"], 0.95),
            "retry_rate": (b["retries"] / b["count"]) if b["count"] else 0.0,
            "tokens": b["tokens"],
            "top_tool_sequences": [
                {"tools": list(seq), "count": n} for seq, n in b["seq"].most_common(5)
            ],
        }
    return out


def format_summary(summary: Mapping[str, Any], since: str) -> str:
    lines = [f"traces summarize --since {since}", ""]
    if not summary:
        lines.append("no traces in window")
        return "\n".join(lines)
    hdr = f"{'task_type':<24}{'count':>8}{'p50_ms':>10}{'p95_ms':>10}{'retry_rate':>12}"
    lines += [hdr, "-" * len(hdr)]
    for task_type in sorted(summary, key=lambda t: -summary[t]["count"]):
        s = summary[task_type]
        lines.append(
            f"{task_type:<24}{s['count']:>8}"
            f"{(s['p50_ms'] or 0):>10.0f}{(s['p95_ms'] or 0):>10.0f}"
            f"{s['retry_rate']*100:>11.1f}%"
        )
    lines.append("")
    for task_type in sorted(summary):
        seqs = summary[task_type]["top_tool_sequences"]
        if not seqs:
            continue
        lines.append(f"{task_type} top tool sequences:")
        for item in seqs:
            lines.append(f"  {item['count']:>5}  {' -> '.join(item['tools']) or '(none)'}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="traces")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_sum = sub.add_parser("summarize", help="aggregate traces in a window")
    p_sum.add_argument("--since", default="7d")
    p_sum.add_argument("--trace-dir", default=str(TRACE_DIR))
    args = parser.parse_args(argv)

    if args.cmd == "summarize":
