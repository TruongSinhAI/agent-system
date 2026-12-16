"""
kb.baselines — per-task-type performance baseline calculator.

Computes p50/p95/p99 latency, token cost, and step count per task type from
the success trace log, persists them to knowledge/baselines.json, and exposes
the CLI command:

    kb baseline [--task-type X] [--window 7d] [--log PATH] [--out PATH]

Drift arrows compare the current window against the previous (equally sized)
window. A task type whose current p95 exceeds 1.5x its trailing baseline is
flagged SLOWING.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

TRACE_LOG_DEFAULT = Path("knowledge/traces.jsonl")
BASELINES_DEFAULT = Path("knowledge/baselines.json")

SLOWING_RATIO = 1.5
WINDOWS = {"24h": timedelta(hours=24), "3d": timedelta(days=3),
           "7d": timedelta(days=7), "30d": timedelta(days=30)}

ARROW_UP, ARROW_DOWN, ARROW_FLAT = "▲", "▼", "→"


# --------------------------------------------------------------------------- #
# Trace records
# --------------------------------------------------------------------------- #

@dataclass
class Trace:
    task_type: str
    ts: datetime
    latency_ms: float
    tokens: int
    steps: int
    success: bool


_TS_FORMATS = ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
               "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ",
               "%Y-%m-%d %H:%M:%S")


def _parse_ts(raw: str) -> datetime:
    raw = raw.strip()
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(f"unparseable timestamp: {raw!r}") from exc


def load_traces(path: Path) -> List[Trace]:
    """Read the success trace log; malformed lines are skipped."""
    traces: List[Trace] = []
    if not path.exists():
        return traces
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                traces.append(Trace(
                    task_type=str(rec.get("task_type") or rec.get("type") or "unknown"),
                    ts=_parse_ts(str(rec.get("ts") or rec.get("timestamp"))),
                    latency_ms=float(rec.get("latency_ms", rec.get("latency", 0.0))),
                    tokens=int(rec.get("tokens", rec.get("token_cost", 0))),
                    steps=int(rec.get("steps", rec.get("step_count", 0))),
                    success=bool(rec.get("success", True)),
                ))
            except (ValueError, TypeError, json.JSONDecodeError):
                print(f"warn: skipping malformed trace line {lineno}", file=sys.stderr)
    return traces


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #

def percentile(values: Sequence[float], pct: float) -> float:
    """Nearest-rank-free linear-interpolation percentile (0 <= pct <= 100)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo))


@dataclass
class Stats:
    n: int = 0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    p99_latency_ms: float = 0.0
    p50_tokens: float = 0.0
    p95_tokens: float = 0.0
    p50_steps: float = 0.0
    p95_steps: float = 0.0
    mean_latency_ms: float = 0.0
    mean_tokens: float = 0.0

    @property
    def empty(self) -> bool:
        return self.n == 0


def summarize(traces: Iterable[Trace]) -> Stats:
    lat = [t.latency_ms for t in traces]
    tok = [float(t.tokens) for t in traces]
    stp = [float(t.steps) for t in traces]
    if not lat:
        return Stats()
    return Stats(
        n=len(lat),
        p50_latency_ms=percentile(lat, 50),
        p95_latency_ms=percentile(lat, 95),
        p99_latency_ms=percentile(lat, 99),
        p50_tokens=percentile(tok, 50),
        p95_tokens=percentile(tok, 95),
        p50_steps=percentile(stp, 50),
        p95_steps=percentile(stp, 95),
        mean_latency_ms=sum(lat) / len(lat),
        mean_tokens=sum(tok) / len(tok),
    )


# --------------------------------------------------------------------------- #
# Baseline model
# --------------------------------------------------------------------------- #

@dataclass
class TaskBaseline:
    task_type: str
    current: Stats = field(default_factory=Stats)
    previous: Stats = field(default_factory=Stats)
    trailing: Stats = field(default_factory=Stats)   # baseline used for drift
    window: str = "7d"
    generated_at: str = ""
    slowing: bool = False
    p95_ratio: float = 1.0

    def to_json(self) -> dict:
        return asdict(self)


def _drift(cur: float, prev: float) -> str:
    if prev <= 0:
        return ARROW_FLAT if cur <= 0 else ARROW_UP
    ratio = cur / prev
    if ratio > 1.02:
        return ARROW_UP
    if ratio < 0.98:
        return ARROW_DOWN
    return ARROW_FLAT


def _pct(cur: float, prev: float) -> str:
    if prev <= 0:
        return "n/a"
    return f"{(cur / prev - 1) * 100:+.1f}%"


def compute_baselines(traces: Sequence[Trace], window: str,
                      only: Optional[str] = None) -> Dict[str, TaskBaseline]:
    delta = WINDOWS[window]
    now = datetime.now(timezone.utc)
    cur_start, prev_start = now - delta, now - 2 * delta

    buckets: Dict[str, Dict[str, List[Trace]]] = {}
    for t in traces:
        if not t.success:
            continue
        if only and t.task_type != only:
            continue
        buckets.setdefault(t.task_type, {"cur": [], "prev": [], "trail": []})
        if t.ts >= cur_start:
            buckets[t.task_type]["cur"].append(t)
        elif t.ts >= prev_start:
            buckets[t.task_type]["prev"].append(t)
        buckets[t.task_type]["trail"].append(t)

    stamp = now.isoformat()
    out: Dict[str, TaskBaseline] = {}
    for task_type, b in sorted(buckets.items()):
        cur, prev = summarize(b["cur"]), summarize(b["prev"])
        trail = summarize(b["