```python
"""Quality-metrics layer.

Computes four signals beyond binary success:

  * first_attempt_success_rate  -- attempts == 1 / total tasks
  * latency p50 / p95           -- per task_type
  * tokens_per_task             -- per task_type
  * near_miss                   -- tasks that succeeded but used a fallback
                                   path, a retry, or a degraded model

Persists to ``metrics/daily/YYYY-MM-DD.json`` and renders the
``Quality Drift`` dashboard widget (7-day sparklines per signal, amber
threshold when first_attempt_success_rate < 95%).
"""

from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

METRICS_DIR = Path(os.environ.get("QUALITY_METRICS_DIR", "metrics"))
DAILY_DIR = METRICS_DIR / "daily"

FIRST_ATTEMPT_AMBER_THRESHOLD = 0.95
SPARKLINE_DAYS = 7
SPARKLINE_RAMP = " .:-=+*#%@"


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class TaskResult:
    """One completed task as reported by the runner."""

    task_type: str
    success: bool
    attempts: int = 1
    latency_ms: float = 0.0
    tokens: int = 0
    used_fallback: bool = False
    retried: bool = False
    degraded_model: bool = False

    @property
    def near_miss(self) -> bool:
        """Succeeded, but not on the clean path."""
        return self.success and (
            self.used_fallback or self.retried or self.degraded_model
        )


@dataclass
class QualityMetrics:
    total: int = 0
    first_attempt_successes: int = 0
    near_miss_count: int = 0
    latency_by_type: Dict[str, List[float]] = field(default_factory=lambda: defaultdict(list))
    tokens_by_type: Dict[str, List[int]] = field(default_factory=lambda: defaultdict(list))

    def record(self, result: TaskResult) -> None:
        self.total += 1
        if result.success and result.attempts == 1:
            self.first_attempt_successes += 1
        if result.near_miss:
            self.near_miss_count += 1
        self.latency_by_type[result.task_type].append(float(result.latency_ms))
        self.tokens_by_type[result.task_type].append(int(result.tokens))

    def extend(self, results: Iterable[TaskResult]) -> "QualityMetrics":
        for result in results:
            self.record(result)
        return self

    # -- signals -----------------------------------------------------------
    def first_attempt_success_rate(self) -> float:
        if self.total == 0:
            return 0.0
        return self.first_attempt_successes / self.total

    def latency_percentiles(self) -> Dict[str, Dict[str, float]]:
        out: Dict[str, Dict[str, float]] = {}
        for task_type, samples in self.latency_by_type.items():
            out[task_type] = {
                "p50": _percentile(samples, 50),
                "p95": _percentile(samples, 95),
                "count": len(samples),
            }
        return out

    def tokens_per_task(self) -> Dict[str, float]:
        return {
            task_type: (sum(values) / len(values) if values else 0.0)
            for task_type, values in self.tokens_by_type.items()
        }

    def to_dict(self) -> Dict[str, object]:
        return {
            "total": self.total,
            "first_attempt_successes": self.first_attempt_successes,
            "first_attempt_success_rate": round(self.first_attempt_success_rate(), 6),
            "near_miss_count": self.near_miss_count,
            "latency_ms": self.latency_percentiles(),
            "tokens_per_task": {k: round(v, 3) for k, v in self.tokens_per_task().items()},
        }


def _percentile(samples: Sequence[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return float(ordered[low] + (ordered[high] - ordered[low]) * frac)


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------
def daily_path(day: date) -> Path:
    return DAILY_DIR / f"{day.isoformat()}.json"


def persist(metrics: QualityMetrics, day: Optional[date] = None) -> Path:
    day = day or date.today()
    path = daily_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "date": day.isoformat(),
        "generated_at": datetime.utcnow().isoformat() + "Z",
        **metrics.to_dict(),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def load_day(day: date) -> Optional[Dict[str, object]]:
    path = daily_path(day)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def load_window(days: int = SPARKLINE_DAYS, end: Optional[date] = None) -> List[Dict[str, object]]:
    end = end or date.today()
    out: List[Dict[str, object]] = []
    for offset in range(days - 1, -1, -1):
        day = end - timedelta(days=offset)
        record = load_day(day)
        if record is not None:
            record.setdefault("date", day.isoformat())
            out.append(record)
    return out


# --------------------------------------------------------------------------
# Dashboard widget: 'Quality Drift'
# --------------------------------------------------------------------------
def _sparkline(values: Sequence[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    chars = []
    for value in values:
        if span == 0:
            index = len(SPARKLINE_RAMP) // 2
        else:
            index = int((value - lo) / span * (len(SPARKLINE_RAMP) - 1))
        chars.append(SPARKLINE_RAMP[index])
    return "".join(chars)


def _series(window: Sequence[Mapping[str, object]], extractor) -> List[float]:
    out = []
    for record in window:
        try:
            out.append(float(extractor(record)))
        except (TypeError, ValueError):
            out.append(0.0)
    return out


def render_quality_drift(window: Optional[Sequence[Mapping[str, object]]] = None) -> str:
    window = list(window) if window is not None else load_window()
    days = [str(r.get("date", "?")) for r in window]

    fas = _series(window, lambda r: r.get("first_attempt_success_rate", 0.0))
    near = _series(window, lambda r: r.get("near_miss_count", 0))

    p50 = _series(window, lambda r: _mean_percentile(r, "p50"))
    p95 = _series(window, lambda r: _mean_percentile(r, "p95"))
    tpt = _series(window, lambda r: _mean_tokens(r))

    lines: List[str] = []
    lines.append("Quality Drift")
    lines.append("-" * len("Quality Drift"))
    lines.append(f"window: {days[0] if days else '-'} .. {days[-1] if days else '-'} ({len(days)}d)")
    lines.append("")
    lines.append(f