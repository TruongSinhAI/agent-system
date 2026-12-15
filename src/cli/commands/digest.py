"""`system digest` — one-shot operational summary of the agent system.

Produces the numbers that used to require four separate commands:

  * tasks executed today
  * success rate
  * mean / p50 / p95 latency, broken down per ``task_type``
  * token usage and cost totals
  * near-miss count and the top-3 near-miss reasons
  * knowledge-base entry count and 7-day growth rate
  * the top-5 most-reused knowledge patterns

``--json`` emits a machine-readable payload for scripting; ``--since`` widens
the window (default ``7d``).  The same payload is rendered as a widget inside
the existing status dashboard.

The weekly compounding report (``--format md``) adds the per-signature view:
top-5 prompt signatures by volume with median duration and cost per run, the
quality-score distribution, KB growth split into entries added vs. entries
reused, and a ``reused N times`` counter for every KB entry.  Markdown output
is archived under ``reports/weekly/`` and the report is scheduled as a cron
job every Sunday at 06:00 (``0 6 * * 0``).
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Protocol, Sequence

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

COMMAND_NAME = "system digest"
WIDGET_ID = "system.digest"
WIDGET_TITLE = "System digest"

DEFAULT_SINCE = "7d"
TOP_PATTERNS = 5
TOP_REASONS = 3

_SINCE_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

# weekly compounding report
TOP_SIGNATURES = 5
WEEKLY_WINDOW = "7d"
REPORT_DIR = Path("reports") / "weekly"
CRON_SCHEDULE = "0 6 * * 0"  # every Sunday 06:00
CRON_COMMAND = "system digest --format md --archive"
QUALITY_BUCKETS = ((0, 2), (2, 4), (4, 6), (6, 8), (8, 10))


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def parse_since(value: str, *, now: datetime | None = None) -> timedelta:
    """Parse ``7d`` / ``36h`` / ``30m`` / ``2w`` into a timedelta."""
    text = (value or "").strip().lower()
    if not text:
        return timedelta(days=7)
    unit = text[-1]
    if unit not in _SINCE_UNITS:
        raise ValueError(f"unsupported --since unit {unit!r}; use m/h/d/w")
    try:
        amount = int(text[:-1])
    except ValueError as exc:  # pragma: no cover - argparse surfaces this
        raise ValueError(f"unsupported --since value {value!r}") from exc
    if amount <= 0:
        raise ValueError("--since must be a positive duration")
    return timedelta(**{_SINCE_UNITS[unit]: amount})


def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolation percentile over an unmodified copy of *values*."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] + (ordered[high] - ordered[low]) * frac)


def median(values: Sequence[float]) -> float:
    """Median duration; ``0.0`` for an empty sequence."""
    return percentile(values, 50.0)


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _rate(numerator: float, denominator: float) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _money(amount: float) -> str:
    return f"${amount:,.4f}"


# --------------------------------------------------------------------------
# payload shapes
# --------------------------------------------------------------------------


@dataclass
class LatencySummary:
    task_type: str
    count: int
    mean_ms: float
    p50_ms: float
    p95_ms: float


@dataclass
class NearMissReason:
    reason: str
    count: int
    share: float


@dataclass
class KnowledgePattern:
    pattern_id: str
    label: str
    reuses: int


@dataclass
class SignatureStat:
    signature: str
    volume: int
    median_ms: float
    cost_total: float
    cost_per_run: float


@dataclass
class QualityBucket:
    low: int
    high: int
    count: int
    share: float


@dataclass
class KbGrowth:
    entries_added: int
    entries_reused: int
    net_growth: float


@dataclass
class KbReuse:
    entry_id: str
    label: str
    reuses: int


@dataclass
class WeeklyReport:
    generated_at: str
    window: str
    signatures: List[SignatureStat] = field(default_factory=list)
    quality_distribution: List[QualityBucket] = field(default_factory=list)
    kb_growth: KbGrowth = field(
        default_factory=lambda: KbGrowth(0, 0, 0.0)
    )
    kb_reuse: List[KbReuse] = field(default_factory=list)
    total_runs: int = 0
    total_cost: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Digest:
    generated_at: str
    window: str
    tasks_today: int
    tasks_in_window: int
    success_rate: float
    latency: List[LatencySummary] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_total: float = 0.0
    near_misses: int = 0
    near_miss_reasons: List[NearMissReason] = field(default_factory=list)
    kb_entries: int = 0
    kb_growth_7d: float = 0.0
    kb_growth_pct_7d: float = 0.0
    top_patterns: List[KnowledgePattern] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------
# store protocol (implemented by the app's task / kb stores)
# --------------------------------------------------------------------------


class DigestStore(Protocol):
    def tasks_today(self) -> int: ...
    def tasks