```python
#!/usr/bin/env python3
"""
Success Ledger — weekly aggregation job.

Aggregates the last 7 days of task traces into per-task-class statistics, where a
"task class" is a cluster of runs sharing the same tool-sequence signature. For each
class it computes:

  * count            — number of runs in the window
  * p50 / p95        — median and 95th-percentile wall-clock latency (seconds)
  * mean_tokens      — mean token consumption across runs
  * efficiency_score — baseline_tokens / actual_tokens (mean tokens vs. baseline)
  * flag             — 'slow-but-stable' when p95 latency > 2x p50 latency

Outputs:
  * reports/weekly_ledger_<date>.md   — human-readable markdown report
  * reports/weekly_ledger.json        — machine-readable report
  * registers itself as a scheduled task (cron) via --install-cron

Usage:
    python success_ledger.py [--days 7] [--traces PATH] [--reports-dir DIR]
                             [--install-cron] [--cron-spec "0 6 * * 1"]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_WINDOW_DAYS = 7
DEFAULT_TRACES_PATH = Path("data/traces.jsonl")
DEFAULT_REPORTS_DIR = Path("reports")
DEFAULT_BASELINE_TOKENS = 4096
DEFAULT_CRON_SPEC = "0 6 * * 1"  # Mondays 06:00
SLOW_BUT_STABLE_RATIO = 2.0

# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


@dataclass
class Trace:
    """A single recorded task run."""

    task_id: str
    started_at: datetime
    latency_s: float
    tokens: int
    tool_sequence: list[str]
    baseline_tokens: int = DEFAULT_BASELINE_TOKENS


@dataclass
class ClassStats:
    """Aggregated statistics for one task class."""

    signature: str
    count: int = 0
    latencies: list[float] = field(default_factory=list)
    tokens: list[int] = field(default_factory=list)
    baseline_tokens: list[int] = field(default_factory=list)

    # derived
    p50_latency_s: float = 0.0
    p95_latency_s: float = 0.0
    mean_tokens: float = 0.0
    mean_baseline_tokens: float = 0.0
    efficiency_score: float = 0.0
    flag: Optional[str] = None

    def finalize(self) -> None:
        self.p50_latency_s = _percentile(self.latencies, 50)
        self.p95_latency_s = _percentile(self.latencies, 95)
        self.mean_tokens = statistics.fmean(self.tokens) if self.tokens else 0.0
        self.mean_baseline_tokens = (
            statistics.fmean(self.baseline_tokens) if self.baseline_tokens else 0.0
        )
        actual = self.mean_tokens or 1.0
        self.efficiency_score = self.mean_baseline_tokens / actual
        if self.p50_latency_s > 0 and self.p95_latency_s > SLOW_BUT_STABLE_RATIO * self.p50_latency_s:
            self.flag = "slow-but-stable"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _percentile(values: Iterable[float], pct: float) -> float:
    vals = sorted(values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    frac = k - lo
    return float(vals[lo] * (1 - frac) + vals[hi] * frac)


def signature_of(tool_sequence: list[str]) -> str:
    """Tool-sequence signature used as the clustering key for a task class."""
    return "->".join(tool_sequence) if tool_sequence else "<no-tools>"


def parse_trace(raw: dict) -> Optional[Trace]:
    try:
        started = datetime.fromisoformat(raw["started_at"].replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return Trace(
            task_id=str(raw["task_id"]),
            started_at=started,
            latency_s=float(raw["latency_s"]),
            tokens=int(raw["tokens"]),
            tool_sequence=[str(t) for t in raw.get("tool_sequence", [])],
            baseline_tokens=int(raw.get("baseline_tokens", DEFAULT_BASELINE_TOKENS)),
        )
    except (KeyError, TypeError, ValueError):
        return None


def load_traces(path: Path, since: datetime) -> Iterator[Trace]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            trace = parse_trace(raw)
            if trace is not None and trace.started_at >= since:
                yield trace


def aggregate(traces: Iterable[Trace]) -> list[ClassStats]:
    buckets: dict[str, ClassStats] = defaultdict(lambda: ClassStats(signature=""))
    for trace in traces:
        sig = signature_of(trace.tool_sequence)
        bucket = buckets[sig]
        bucket.signature = sig
        bucket.count += 1
        bucket.latencies.append(trace.latency_s)
        bucket.tokens.append(trace.tokens)
        bucket.baseline_tokens.append(trace.baseline_tokens)
    stats = list(buckets.values())
    for bucket in stats:
        bucket.finalize()
    stats.sort(key=lambda s: (-s.count, s.signature))
    return stats


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def render_markdown(stats: list[ClassStats], window_days: int, now: datetime) -> str:
    lines = [
        "# Success Ledger",
        "",
        f"Window: last {window_days} days (through {now:%Y-%m-%d %H:%M %Z})",
        f"Generated: {now.isoformat()}",
        f"Task classes: {len(stats)}",
        "",
        "| Class (tool-sequence signature) | Count | p50 latency (s) | p95 latency (s) | Mean tokens | Efficiency score | Flag |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for s in stats:
        lines.append(
            f"| `{s.signature}` | {s.count} | {s.p50_latency_s:.2f} | "
            f"{s.p95_latency_s:.2f} | {s.mean_tokens:.1f} | "
            f"{s.efficiency_score:.3f} | {s.flag or '—'} |"
        )
    flagged = [s for s in stats if s.flag == "slow-but-stable"]
    lines += [
        "",
        "## Flags",
        "",
        f"`slow-but-stable` — p95 latency exceeds {SLOW_BUT_STABLE_RATIO:g}x p50 latency.",
        "",
    ]
    if flagged:
        for s in flagged:
            lines.append(
                f"- `{s.signature}`: p50 {s.p50_latency_s:.2f}s vs p95 "
                f"{s.p95_latency_s:.2f}s ({s.p95_latency_s / max(s.p50_latency_s, 1e-9):.2f}x)"
            )
    else:
        lines.append("- None.")
    lines.append("")