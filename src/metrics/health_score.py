```python
"""Composite agent health score.

A single 0-100 number that summarises how healthy an agent (or a whole
fleet of agents) is right now, computed from five weighted signals:

    success_rate                 weight 25
    p95_latency_vs_baseline      weight 25
    retry_rate                   weight 20
    token_cost_per_task_vs_baseline  weight 15
    output_validation_rate       weight 15

The score is exposed three ways:

* ``health score --json``      -- machine readable, for CI / alerting
* ``HealthScoreWidget``        -- single-number widget + 7-day sparkline
                                  for the dashboard
* ``metrics/health_history.jsonl`` -- one JSON snapshot per day so the
  trend is chartable.

Usage
-----
    python -m src.dashboard.widgets.health_score --json
    python -m src.dashboard.widgets.health_score --persist
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

#: Weight of each signal.  They sum to 100 so the composite score is
#: already expressed on the 0-100 scale.
WEIGHTS: Dict[str, float] = {
    "success_rate": 25.0,
    "p95_latency_vs_baseline": 25.0,
    "retry_rate": 20.0,
    "token_cost_per_task_vs_baseline": 15.0,
    "output_validation_rate": 15.0,
}

SIGNAL_ORDER: List[str] = list(WEIGHTS)

#: Where daily snapshots are persisted (relative to the repo root).
HISTORY_PATH = Path("metrics") / "health_history.jsonl"

#: How many days of history the dashboard sparkline shows.
SPARKLINE_DAYS = 7

#: Characters used, low -> high density, for the sparkline.
SPARKLINE_RAMP = " ._-=+*#%@"

DEFAULT_BASELINE = {
    "p95_latency_ms": 4000.0,
    "token_cost_per_task": 0.045,
}


# --------------------------------------------------------------------------
# Signal normalisation
# --------------------------------------------------------------------------


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _ratio_score(value: float, good: float, bad: float) -> float:
    """Linear ramp: 1.0 at ``good``, 0.0 at ``bad`` (either direction)."""
    if bad == good:
        return 1.0 if value >= good else 0.0
    return _clamp((value - bad) / (good - bad))


def normalise_success_rate(value: float) -> float:
    """100% success -> 1.0, 60% success -> 0.0."""
    return _ratio_score(float(value), 1.0, 0.60)


def normalise_p95_latency_vs_baseline(value: float) -> float:
    """Ratio of observed p95 to baseline.  <=1.0 is perfect, >=2.0 is zero."""
    value = float(value)
    if value <= 0:
        return 1.0
    return _ratio_score(value, 1.0, 2.0)


def normalise_retry_rate(value: float) -> float:
    """0% retries -> 1.0, >=25% retries -> 0.0."""
    return _ratio_score(float(value), 0.0, 0.25)


def normalise_token_cost_vs_baseline(value: float) -> float:
    """Ratio of observed cost-per-task to baseline.  <=1.0 perfect, >=2.0 zero."""
    value = float(value)
    if value <= 0:
        return 1.0
    return _ratio_score(value, 1.0, 2.0)


def normalise_output_validation_rate(value: float) -> float:
    """100% validated outputs -> 1.0, 50% -> 0.0."""
    return _ratio_score(float(value), 1.0, 0.50)


NORMALISERS = {
    "success_rate": normalise_success_rate,
    "p95_latency_vs_baseline": normalise_p95_latency_vs_baseline,
    "retry_rate": normalise_retry_rate,
    "token_cost_per_task_vs_baseline": normalise_token_cost_vs_baseline,
    "output_validation_rate": normalise_output_validation_rate,
}


# --------------------------------------------------------------------------
# Score object
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class HealthScore:
    """Composite health score plus its per-signal breakdown."""

    score: float
    components: Dict[str, float] = field(default_factory=dict)
    normalised: Dict[str, float] = field(default_factory=dict)
    raw: Dict[str, float] = field(default_factory=dict)
    status: str = "ok"
    computed_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "score": round(self.score, 2),
            "status": self.status,
            "computed_at": self.compute_at(),
            "weights": dict(WEIGHTS),
            "components": {k: round(v, 2) for k, v in self.components.items()},
            "normalised": {k: round(v, 4) for k, v in self.normalised.items()},
            "raw": dict(self.raw),
        }

    def compute_at(self) -> str:
        return self.computed_at

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=False)


def status_for(score: float) -> str:
    if score >= 85:
        return "healthy"
    if score >= 70:
        return "watch"
    if score >= 50:
        return "degraded"
    return "critical"


def compute_health_score(
    signals: Mapping[str, float],
    weights: Optional[Mapping[str, float]] = None,
) -> HealthScore:
    """Combine five raw signals into a 0-100 composite score.

    ``signals`` keys must match :data:`