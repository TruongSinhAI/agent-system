```python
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
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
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


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _rate(numerator: float, denominator: float) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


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
    def tasks_in_window(self, since: datetime) -> Iterable[Mapping[str, Any]]: ...
    def tokens_in_window(self, since: datetime) -> Mapping[str, Any]: ...
    def near_misses_in_window(self, since: datetime) -> Iterable[Mapping[str, Any]]: ...
    def kb_entry_count(self, at: datetime) -> int: ...
    def top_knowledge_patterns(self, limit: int) -> Iterable[Mapping[str, Any]]: ...


# --------------------------------------------------------------------------
# computation
# --------------------------------------------------------------------------


def build_digest(store: DigestStore, *, since: timedelta, now: datetime | None = None) -> Digest:
    now = now or datetime.now(timezone