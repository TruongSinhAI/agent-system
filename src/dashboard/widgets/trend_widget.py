```python
#!/usr/bin/env python3
"""Trends widget: 30-day sparkline dashboard panel.

Renders a compact sparkline set over `metrics/quality.jsonl` and the task log:

  (a) daily task volume
  (b) daily mean quality score
  (c) p50 / p95 latency per top-5 task_type
  (d) token cost per task
  (e) knowledge base entry count and learned-rules count

Usage:
    cli.py --widget trends
    cli.py --widget trends --window 30
    cli.py --widget trends --export png --out reports/trends.png

The same panel is embedded in the daily digest email via `digest.render_panel`.

Thresholds (red / amber / green) are driven by the quality scorer bands in
`quality_scorer.BANDS` so the widget and the scorer never disagree.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_WINDOW_DAYS = 30
QUALITY_JSONL = Path("metrics/quality.jsonl")
TASK_LOG = Path("metrics/tasks.jsonl")
KNOWLEDGE_BASE = Path("metrics/knowledge_base.jsonl")
LEARNED_RULES = Path("metrics/learned_rules.jsonl")
TOP_N_TASK_TYPES = 5

# Quality scorer bands (green >= 0.80, amber >= 0.60, red below).
BANDS = {"green": 0.80, "amber": 0.60}

# Latency bands in milliseconds, derived from the same scorer bands:
# green <= p95 of the green band, amber <= p95 of the amber band.
LATENCY_BANDS_MS = {"green": 400.0, "amber": 1200.0}

# Token cost per task bands (tokens/task).
TOKEN_BANDS = {"green": 2500, "amber": 6000}

# Volume floor below which the trend is considered amber (starvation).
VOLUME_FLOOR = 5

SPARK_BLOCKS = " .:-=+*#%@"


# --------------------------------------------------------------------------
# Threshold helpers
# --------------------------------------------------------------------------

def band_for(value: float, bands: dict[str, float], higher_is_better: bool = True) -> str:
    """Map a value onto red/amber/green using the scorer bands."""
    if higher_is_better:
        if value >= bands["green"]:
            return "green"
        if value >= bands["amber"]:
            return "amber"
        return "red"
    if value <= bands["green"]:
        return "green"
    if value <= bands["amber"]:
        return "amber"
    return "red"


def band_glyph(band: str) -> str:
    return {"green": "G", "amber": "A", "red": "R"}.get(band, "?")


# --------------------------------------------------------------------------
# Data loading
# --------------------------------------------------------------------------

@dataclass
class Sample:
    ts: dt.datetime
    task_type: str
    quality: float | None
    latency_ms: float | None
    tokens: int


def _parse_ts(raw: str) -> dt.datetime:
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, AttributeError):
        return dt.datetime.min


def iter_jsonl(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def load_samples(window_days: int, now: dt.datetime | None = None) -> list[Sample]:
    now = now or dt.datetime.utcnow()
    cutoff = now - dt.timedelta(days=window_days)
    out: list[Sample] = []
    for path in (QUALITY_JSONL, TASK_LOG):
        for rec in iter_jsonl(path):
            ts = _parse_ts(str(rec.get("ts") or rec.get("timestamp") or ""))
            if ts < cutoff:
                continue
            out.append(
                Sample(
                    ts=ts,
                    task_type=str(rec.get("task_type") or "unknown"),
                    quality=rec.get("quality_score"),
                    latency_ms=rec.get("latency_ms"),
                    tokens=int(rec.get("tokens") or 0),
                )
            )
    out.sort(key=lambda s: s.ts)
    return out


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------

@dataclass
class DayBucket:
    volume: int = 0
    quality_sum: float = 0.0
    quality_n: int = 0
    latency: list[float] = field(default_factory=list)
    tokens: int = 0


def bucket_by_day(samples: Sequence[Sample], window_days: int,
                  now: dt.datetime | None = None) -> list[DayBucket]:
    now = now or dt.datetime.utcnow()
    days = [now.date() - dt.timedelta(days=i) for i in range(window_days - 1, -1, -1)]
    index = {d: DayBucket() for d in days}
    for s in samples:
        b = index.get(s.ts.date())
        if b is None:
            continue
        b.volume += 1
        b.tokens += s.tokens
        if s.quality is not None:
            b.quality_sum += float(s.quality)
            b.quality_n += 1
        if s.latency_ms is not None:
            b.latency.append(float(s.latency_ms))
    return [index[d] for d in days]


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * pct / 100.0
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered lo + (ordered[hi] - ordered[lo]) * (k - lo)


def top_task_types(samples: Sequence[Sample], n: int = TOP_N_TASK_TYPES) -> list[str]:
    counts: dict[str, int] = defaultdict(int)
    for s in samples:
        counts[s.task_type] += 1
    return [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


def latency_by_type(samples: Sequence[Sample], types: Sequence[str]) -> dict[str, tuple[float, float]]:
    grouped: dict[str, list[float]] = {t: [] for t in types}
    for s in samples:
        if s.latency_ms is not None and s.task_type in grouped:
            grouped[s.task_type].append(float(s.latency_ms))
    return {t: (percentile(v, 50), percentile(v, 95)) for t, v in grouped.items()}


def count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with path.open("r", encoding="utf-8") as fh:
        return sum(1 for line in fh if line.strip())


# --------------------------------------------------------------------------
# Sparkline rendering
# --------------------------------------------------------------------------

def sparkline(values: Sequence[float], width: int = 30) -> str:
    vals = list(values)[-width:]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    span = hi - lo
    out = []
    for v in vals:
        if span <= 0:
            idx = len(SPARK_BLOCKS) // 2
        else:
            idx = int((v - lo) / span * (len(SPARK_BLOCKS) - 1))
        out.append(SPARK_BLOCKS[idx])