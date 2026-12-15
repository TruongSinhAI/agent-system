```python
"""metrics/drift.py — rolling-baseline drift detection for task classes.

Computes a 7-day rolling baseline per task class over three signals:
  * duration_ms
  * token_count
  * tool_call_count

Emits an alert when:
  * today's p95 for a signal exceeds the baseline p95 by more than 40%, or
  * a task class's share of total volume shifts by more than 2x.

Wired into `metrics drift --alert slack` and surfaced as the 'Drift'
widget on the dashboard, adjacent to the success-rate tile.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

BASELINE_WINDOW_DAYS = 7
P95_PCT = 95.0
P95_EXCEED_RATIO = 1.40          # >40% above baseline p95
VOLUME_SHARE_SHIFT_RATIO = 2.0   # share moves by >2x
SIGNALS = ("duration_ms", "token_count", "tool_call_count")


# --------------------------------------------------------------------------
# statistics helpers
# --------------------------------------------------------------------------
def p95(values: Sequence[float]) -> float:
    """Nearest-rank p95; returns 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, int(round((P95_PCT / 100.0) * len(ordered))))
    return float(ordered[min(rank, len(ordered)) - 1])


def mean(values: Sequence[float]) -> float:
    return statistics.fmean(values) if values else 0.0


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class TaskRecord:
    task_class: str
    day: date
    duration_ms: float
    token_count: float
    tool_call_count: float


@dataclass
class DriftFinding:
    task_class: str
    kind: str            # "p95_exceeds" | "volume_share_shift"
    signal: str
    baseline: float
    current: float
    ratio: float
    threshold: float

    @property
    def severity(self) -> str:
        if self.ratio >= 2.0 * self.threshold:
            return "critical"
        return "warning"

    def render(self) -> str:
        if self.kind == "p95_exceeds":
            return (
                f"[{self.severity}] {self.task_class}: {self.signal} p95 "
                f"{self.current:.1f} vs baseline {self.baseline:.1f} "
                f"({self.ratio:.2f}x > {self.threshold:.2f}x)"
            )
        return (
            f"[{self.severity}] {self.task_class}: volume share "
            f"{self.current:.3f} vs baseline {self.baseline:.3f} "
            f"({self.ratio:.2f}x > {self.threshold:.2f}x)"
        )


@dataclass
class DriftReport:
    day: date
    findings: List[DriftFinding] = field(default_factory=list)
    baselines: Dict[str, Dict[str, float]] = field(default_factory=dict)
    shares: Dict[str, float] = field(default_factory=dict)

    @property
    def clean(self) -> bool:
        return not self.findings


# --------------------------------------------------------------------------
# detection
# --------------------------------------------------------------------------
class DriftDetector:
    """Rolling 7-day baseline drift detection, per task class."""

    def __init__(
        self,
        window_days: int = BASELINE_WINDOW_DAYS,
        p95_threshold: float = P95_EXCEED_RATIO,
        share_threshold: float = VOLUME_SHARE_SHIFT_RATIO,
    ) -> None:
        self.window_days = window_days
        self.p95_threshold = p95_threshold
        self.share_threshold = share_threshold

    # -- baseline ---------------------------------------------------------
    def baseline_window(self, day: date) -> Iterable[date]:
        return (day - timedelta(days=i) for i in range(1, self.window_days + 1))

    def compute_baselines(
        self, records: Sequence[TaskRecord], day: date
    ) -> Dict[str, Dict[str, float]]:
        window = set(self.baseline_window(day))
        buckets: Dict[str, Dict[str, List[float]]] = defaultdict(
            lambda: {s: [] for s in SIGNALS}
        )
        for rec in records:
            if rec.day in window:
                for signal in SIGNALS:
                    buckets[rec.task_class][signal].append(
                        float(getattr(rec, signal))
                    )
        return {
            tc: {s: p95(vals) for s, vals in sigs.items() if vals}
            for tc, sigs in buckets.items()
        }

    def compute_shares(
        self, records: Sequence[TaskRecord], days: Iterable[date]
    ) -> Dict[str, float]:
        wanted = set(days)
        totals: Dict[str, int] = defaultdict(int)
        for rec in records:
            if rec.day in wanted:
                totals[rec.task_class] += 1
        grand = sum(totals.values())
        if not grand:
            return {}
        return {tc: n / grand for tc, n in totals.items()}

    # -- detection --------------------------------------------------------
    def detect(
        self, records: Sequence[TaskRecord], day: date
    ) -> DriftReport:
        report = DriftReport(day=day)
        report.baselines = self.compute_baselines(records, day)
        today = [r for r in records if r.day == day]
        if not today:
            return report

        today_by_class: Dict[str, List[TaskRecord]] = defaultdict(list)
        for rec in today:
            today_by_class[rec.task_class].append(rec)

        baseline_days = list(self.baseline_window(day))
        report.shares = self.compute_shares(records, baseline_days + [day])
        baseline_shares = self.compute_shares(records, baseline_days)

        for task_class, recs in sorted(today_by_class.items()):
            base = report.baselines.get(task_class, {})
            for signal in SIGNALS:
                base_val = base.get(signal)
                if not base_val:
                    continue
                cur_val = p95([float(getattr(r, signal)) for r in recs])
                ratio = cur_val / base_val if base_val else 0.0
                if ratio > self.p95_threshold:
                    report.findings.append(
                        DriftFinding(
                            task_class=task_class,
                            kind="p95_exceeds",
                            signal=signal,
                            baseline=base_val,
                            current=cur_val,
                            ratio=ratio,
                            threshold=self.p95_threshold,
                        )
                    )

            cur_share = report.shares.get(task_class, 0.0)
            base_share = baseline_shares.get(task_class, 0.0)
            if base_share > 0:
                share_ratio = cur_share / base_share
                if share_ratio > self.share_threshold:
                    report.findings.append(
                        DriftFinding(
                            task_class=task_class,
                            kind="volume_share_shift",
                            signal="volume_share",
                            baseline=base_share,
                            current=cur_share,
                            ratio=share_ratio,
                            threshold=self.share_threshold,
                        )
                    )
        return report


# --------------------------------------------------------------------------
# alerting
# --------------------------------------------------------------------------
def alert_slack(report: DriftReport, webhook_url: str) -> int:
    """POST a Slack alert for a drift report. Returns findings sent."""
    if report.clean:
        return 0
    lines = [f"*Metrics drift — {report.day.isoformat()}*"]
    lines += [f"• {f.render()}" for f in report.findings]
    payload = {"text": "\n".join(lines)}
    try:
        import urllib.request

        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception as exc:  # pragma: no cover - transport failure
        print(f"slack alert failed: {exc}", file=sys.stderr)
        return 0
    return len(report.findings)


