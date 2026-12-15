```python
"""Volume and latency baseline monitor.

Maintains a 28-day rolling baseline (mean and standard deviation) for:

* daily task count
* per-task-type p95 latency

The baseline is recomputed nightly.  An alert is emitted when:

* today's task count falls outside ``mean +/- 3 * sigma``
* any task type's p95 latency exceeds its baseline by more than 50%

State is persisted to ``state/baseline.json`` and an ``alerts`` array is
included in the digest output.
"""

from __future__ import annotations

import json
import math
import os
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

STATE_PATH = os.path.join("state", "baseline.json")

WINDOW_DAYS = 28
COUNT_SIGMA = 3.0
LATENCY_RATIO = 1.5  # baseline p95 * 1.5 -> +50%
MIN_SAMPLES = 3      # below this, sigma is unreliable; skip alerts


# ---------------------------------------------------------------------------
# State model
# ---------------------------------------------------------------------------


@dataclass
class Baseline:
    """Rolling statistics for a single metric."""

    mean: float = 0.0
    stddev: float = 0.0
    samples: int = 0
    updated: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mean": self.mean,
            "stddev": self.stddev,
            "samples": self.samples,
            "updated": self.updated,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Baseline":
        return cls(
            mean=float(raw.get("mean", 0.0)),
            stddev=float(raw.get("stddev", 0.0)),
            samples=int(raw.get("samples", 0)),
            updated=raw.get("updated"),
        )


@dataclass
class MonitorState:
    """Persisted monitor state."""

    history: Dict[str, List[float]] = field(default_factory=dict)
    count_baseline: Baseline = field(default_factory=Baseline)
    latency_baselines: Dict[str, Baseline] = field(default_factory=dict)
    last_run: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "window_days": WINDOW_DAYS,
            "history": self.history,
            "count_baseline": self.count_baseline.to_dict(),
            "latency_baselines": {
                k: v.to_dict() for k, v in self.latency_baselines.items()
            },
            "last_run": self.last_run,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "MonitorState":
        state = cls(
            history={
                k: [float(x) for x in v]
                for k, v in dict(raw.get("history", {})).items()
            },
            count_baseline=Baseline.from_dict(raw.get("count_baseline", {})),
            latency_baselines={
                k: Baseline.from_dict(v)
                for k, v in dict(raw.get("latency_baselines", {})).items()
            },
            last_run=raw.get("last_run"),
        )
        return state


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def load_state(path: str = STATE_PATH) -> MonitorState:
    if not os.path.exists(path):
        return MonitorState()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return MonitorState.from_dict(json.load(fh))
    except (OSError, ValueError, TypeError):
        return MonitorState()


def save_state(state: MonitorState, path: str = STATE_PATH) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state.to_dict(), fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Statistics helpers
# ---------------------------------------------------------------------------


def _summarise(values: Sequence[float]) -> Baseline:
    if not values:
        return Baseline()
    mean = statistics.fmean(values)
    stddev = statistics.stdev(values) if len(values) > 1 else 0.0
    return Baseline(
        mean=mean,
        stddev=stddev,
        samples=len(values),
        updated=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def _prune(history: Dict[str, List[float]], today: date) -> Dict[str, List[float]]:
    cutoff = today - timedelta(days=WINDOW_DAYS - 1)
    pruned: Dict[str, List[float]] = {}
    for key, values in history.items():
        kept = [v for v in values if v is not None]
        if kept:
            pruned[key] = kept[-WINDOW_DAYS:]
    return pruned


# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------


class BaselineMonitor:
    """Records daily observations and evaluates alerts against the baseline."""

    def __init__(self, state_path: str = STATE_PATH) -> None:
        self.state_path = state_path
        self.state = load_state(state_path)

    # -- recording ---------------------------------------------------------

    def record(
        self,
        day: date,
        task_count: int,
        latency_by_type: Mapping[str, float],
    ) -> None:
        key = day.isoformat()
        history = self.state.history
        history[key] = [float(task_count)]
        for task_type, p95 in latency_by_type.items():
            history.setdefault(f"p95::{task_type}", []).append(float(p95))
        self.state.history = _prune(history, day)

    # -- nightly recompute -------------------------------------------------

    def recompute(self, today: Optional[date] = None) -> None:
        today = today or date.today()
        self.state.history = _prune(self.state.history, today)

        counts = [
            values[0]
            for key, values in self.state.history.items()
            if not key.startswith("p95::") and values
        ]
        self.state.count_baseline = _summarise(sorted(counts))

        latency: Dict[str, Baseline] = {}
        for key, values in self.state.history.items():
            if not key.startswith("p95::") or not values:
                continue
            task_type = key.split("::", 1)[1]
            latency[task_type] = _summarise(values)
        self.state.latency_baselines = latency
        self.state.last_run = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # -- alerting ----------------------------------------------------------

    def evaluate(
        self,
        day: date,
        task_count: int,
        latency_by_type: Mapping[str, float],
    ) -> List[Dict[str, Any]]:
        alerts: List[Dict[str, Any]] = []
        cb = self.state.count_baseline

        if cb.samples >= MIN_SAMPLES and cb.stddev > 0:
            low = cb.mean - COUNT_SIGMA * cb.stddev
            high = cb.mean + COUNT_SIGMA * cb.stddev
            if task_count < low or task_count > high:
                alerts.append(
                    {
                        "type": "volume_out_of_band",
                        "day": day.isoformat(),
                        "count": task_count,
                        "mean": round(cb.mean, 3),
                        "stddev": round(cb.stddev, 3),
                        "lower": round(low, 3),
                        "upper": round(high, 3),
                        "sigma": COUNT_SIGMA,
                        "message": (
                            f"Daily task count {task_count} outside "
                            f"{cb.mean:.1f} +/- {COUNT_SIGMA:g} sigma "
                            f"[{low:.1f}, {high:.1f}]"
                        ),
                    }
                )

        for task_type, p95 in latency_by_type.items():
            base = self.state.latency_baselines.get(task_type)
            if base is None or base.samples < MIN_SAMPLES:
                continue
            threshold = base