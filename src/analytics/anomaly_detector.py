```python
"""analytics.py — rolling-baseline statistical anomaly detection for task telemetry.

Maintains a 30-day rolling baseline (mean, std) for:
  * daily task volume
  * p95 latency
  * token cost per task type

Any day whose metric deviates by more than 2.5 sigma is flagged, alerted to the
configured channel, and appended to knowledge/base.jsonl as an incident entry:

    {"type": "anomaly", "metric": ..., "value": ..., "baseline": ..., "sigma": ...}

CLI:
    analytics baseline --show      # inspect current thresholds
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

BASELINE_WINDOW_DAYS = 30
DEFAULT_SIGMA_THRESHOLD = 2.5
DEFAULT_KNOWLEDGE_PATH = Path("knowledge/base.jsonl")
DEFAULT_METRICS = ("task_volume", "p95_latency", "token_cost")


# --------------------------------------------------------------------------- #
# Baseline
# --------------------------------------------------------------------------- #
@dataclass
class Baseline:
    """Rolling mean/std for a single metric."""

    metric: str
    window_days: int = BASELINE_WINDOW_DAYS
    samples: List[float] = field(default_factory=list)
    days: List[date] = field(default_factory=list)

    @property
    def n(self) -> int:
        return len(self.samples)

    @property
    def mean(self) -> Optional[float]:
        if self.n < 2:
            return None
        return statistics.fmean(self.samples)

    @property
    def std(self) -> Optional[float]:
        if self.n < 2:
            return None
        return statistics.stdev(self.samples)

    def add(self, day: date, value: float) -> None:
        self.samples.append(float(value))
        self.days.append(day)
        self._trim()

    def _trim(self) -> None:
        cutoff = (self.days[-1] - timedelta(days=self.window_days - 1)) if self.days else None
        while self.samples and cutoff is not None and self.days[0] < cutoff:
            self.samples.pop(0)
            self.days.pop(0)

    def deviation(self, value: float) -> Optional[float]:
        """Signed sigma distance of `value` from the baseline."""
        mean, std = self.mean, self.std
        if mean is None or std is None or std == 0:
            return None
        return (float(value) - mean) / std

    def as_dict(self) -> Dict[str, Any]:
        return {
            "metric": self.metric,
            "window_days": self.window_days,
            "samples": self.n,
            "mean": self.mean,
            "std": self.std,
        }


# --------------------------------------------------------------------------- #
# Detector
# --------------------------------------------------------------------------- #
class AnomalyDetector:
    """Rolling-baseline anomaly detector with alert + incident sinks."""

    def __init__(
        self,
        *,
        window_days: int = BASELINE_WINDOW_DAYS,
        sigma_threshold: float = DEFAULT_SIGMA_THRESHOLD,
        knowledge_path: Path | str = DEFAULT_KNOWLEDGE_PATH,
        alert_channel: Optional[Callable[[str], Any]] = None,
        metrics: Sequence[str] = DEFAULT_METRICS,
    ) -> None:
        self.window_days = window_days
        self.sigma_threshold = sigma_threshold
        self.knowledge_path = Path(knowledge_path)
        self.alert_channel = alert_channel
        self.metrics = tuple(metrics)
        self.baselines: Dict[str, Baseline] = {
            m: Baseline(metric=m, window_days=window_days) for m in self.metrics
        }

    # -- ingestion ---------------------------------------------------------- #
    def observe(self, day: date, metric: str, value: float) -> Optional[Dict[str, Any]]:
        """Record a value and return an incident dict if it is anomalous."""
        baseline = self.baselines.setdefault(
            metric, Baseline(metric=metric, window_days=self.window_days)
        )
        baseline.add(day, value)
        sigma = baseline.deviation(value)
        if sigma is None or abs(sigma) <= self.sigma_threshold:
            return None
        return self._incident(metric, value, baseline, sigma, day)

    def observe_day(
        self, day: date, metrics: Mapping[str, float]
    ) -> List[Dict[str, Any]]:
        """Observe a full day of metrics; returns all incidents raised."""
        incidents: List[Dict[str, Any]] = []
        for metric, value in metrics.items():
            incident = self.observe(day, metric, value)
            if incident:
                incidents.append(incident)
        return incidents

    # -- incident handling -------------------------------------------------- #
    def _incident(
        self,
        metric: str,
        value: float,
        baseline: Baseline,
        sigma: float,
        day: date,
    ) -> Dict[str, Any]:
        entry = {
            "type": "anomaly",
            "metric": metric,
            "value": value,
            "baseline": {
                "mean": baseline.mean,
                "std": baseline.std,
                "window_days": baseline.window_days,
                "samples": baseline.n,
            },
            "sigma": round(sigma, 4),
            "day": day.isoformat(),
        }
        self._alert(entry)
        self._write_incident(entry)
        return entry

    def _alert(self, entry: Mapping[str, Any]) -> None:
        if self.alert_channel is None:
            return
        self.alert_channel(
            "anomaly: {metric}={value:.4g} baseline_mean={mean} "
            "sigma={sigma:.2f} (day {day})".format(
                metric=entry["metric"],
                value=entry["value"],
                mean=entry["baseline"]["mean"],
                sigma=entry["sigma"],
                day=entry["day"],
            )
        )

    def _write_incident(self, entry: Mapping[str, Any]) -> None:
        self.knowledge_path.parent.mkdir(parents=True, exist_ok=True)
        with self.knowledge_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")

    # -- inspection --------------------------------------------------------- #
    def thresholds(self) -> Dict[str, Any]:
        return {
            "window_days": self.window_days,
            "sigma_threshold": self.sigma_threshold,
            "knowledge_path": str(self.knowledge_path),
            "metrics": {
                name: {
                    "mean": b.mean,
                    "std": b.std,
                    "samples": b.n,
                    "upper": None
                    if b.mean is None or b.std is None
                    else b.mean + self.sigma_threshold * b.std,
                    "lower": None
                    if b.mean is None or b.std is None
                    else b.mean - self.sigma_threshold * b.std,
                }
                for name, b in self.baselines.items()
            },
        }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _load_detector(path: Optional[Path]) -> AnomalyDetector:
    detector = AnomalyDetector(knowledge_path=path or DEFAULT_KNOWLEDGE_PATH)
    return detector


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="analytics")
    sub = parser.add_subparsers(dest="command", required=True)

    baseline = sub.add_parser("baseline", help="inspect rolling baselines")
    baseline.add_argument(
        "--show", action="store_true", help="print current thresholds"
    )
    baseline.add_argument(
        "--sigma", type=float, default=DEFAULT_SIGMA_THRESHOLD,
        help="sigma threshold (default: %(default)s)",
    )
    baseline.add_argument(
        "--window", type=int, default=BASELINE_WINDOW_DAYS,
        help="baseline window in days (default: %(default)s)",
    )
    baseline.add_argument(
        "--knowledge", type=Path, default=DEFAULT_KNOWLEDGE_PATH,
        help="path to knowledge/base.jsonl",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "baseline":
        detector = AnomalyDetector(
            window