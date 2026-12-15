```python
"""Volume anomaly detection for the operations dashboard.

Tracks the daily task count over a 14-day rolling window, computes the mean and
standard deviation of that window, and flags any day whose volume falls outside
mean +/- 2.5 sigma.  The check is invoked twice: at end-of-day (final tally) and
on every 100-task increment during the day, so an intra-day spike is surfaced
before the report is generated.

The dashboard renders the same series twice: a sparkline of daily volume and a
line of the success rate.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Iterable, List, Mapping, Optional, Sequence

WINDOW_DAYS = 14
Z_THRESHOLD = 2.5
INCREMENT_TRIGGER = 100

STATUS_OK = "ok"
STATUS_HIGH = "high"
STATUS_LOW = "low"
STATUS_INSUFFICIENT = "insufficient_data"

_SPARK_BARS = " .:-=+*#%@"


# ---------------------------------------------------------------------------
# core check
# ---------------------------------------------------------------------------
def check_volume(count: int, history: Sequence[int]) -> dict:
    """Flag ``count`` against the rolling statistics of ``history``.

    Returns a mapping with:
      * ``status``        -- ``ok`` | ``high`` | ``low`` | ``insufficient_data``
      * ``z_score``       -- (count - mean) / stddev, 0.0 when stddev is 0
      * ``deviation_pct`` -- (count - mean) / mean * 100, 0.0 when mean is 0
    """
    window = list(history)[-WINDOW_DAYS:]

    if len(window) < 2:
        return {"status": STATUS_INSUFFICIENT, "z_score": 0.0, "deviation_pct": 0.0}

    mean = sum(window) / len(window)
    variance = sum((value - mean) ** 2 for value in window) / (len(window) - 1)
    stddev = math.sqrt(variance)

    deviation_pct = ((count - mean) / mean * 100.0) if mean else 0.0

    if stddev <= 0.0:
        return {
            "status": STATUS_OK,
            "z_score": 0.0,
            "deviation_pct": deviation_pct,
        }

    z_score = (count - mean) / stddev

    if z_score > Z_THRESHOLD:
        status = STATUS_HIGH
    elif z_score < -Z_THRESHOLD:
        status = STATUS_LOW
    else:
        status = STATUS_OK

    return {"status": status, "z_score": z_score, "deviation_pct": deviation_pct}


# ---------------------------------------------------------------------------
# rolling tracker
# ---------------------------------------------------------------------------
@dataclass
class VolumeTracker:
    """Rolling 14-day volume buffer with the dashboard hooks attached."""

    history: Deque[int] = field(default_factory=lambda: deque(maxlen=WINDOW_DAYS))
    today: int = 0
    _last_trigger: int = 0
    last_result: Optional[dict] = None

    def record_task(self, n: int = 1) -> Optional[dict]:
        """Accumulate intra-day tasks; check every ``INCREMENT_TRIGGER`` tasks."""
        self.today += n
        if self.today - self._last_trigger >= INCREMENT_TRIGGER:
            self._last_trigger = self.today
            self.last_result = check_volume(self.today, self.history)
        return self.last_result

    def end_of_day(self) -> dict:
        """Finalise the day: push the tally into the window and check it."""
        result = check_volume(self.today, self.history)
        self.history.append(self.today)
        self.today = 0
        self._last_trigger = 0
        self.last_result = result
        return result

    @property
    def mean(self) -> float:
        if not self.history:
            return 0.0
        return sum(self.history) / len(self.history)

    @property
    def stddev(self) -> float:
        if len(self.history) < 2:
            return 0.0
        mean = self.mean
        return math.sqrt(sum((v - mean) ** 2 for v in self.history) / (len(self.history) - 1))


# ---------------------------------------------------------------------------
# dashboard rendering
# ---------------------------------------------------------------------------
def sparkline(values: Iterable[float], width: Optional[int] = None) -> str:
    """Render a volume series as a sparkline string."""
    series = list(values)
    if not series:
        return ""
    if width is not None:
        series = series[-width:]
    low, high = min(series), max(series)
    span = high - low
    if span <= 0:
        return _SPARK_BARS[0] * len(series)
    return "".join(
        _SPARK_BARS[min(len(_SPARK_BARS) - 1, int((v - low) / span * (len(_SPARK_BARS) - 1)))]
        for v in series
    )


def render_dashboard(
    volumes: Sequence[int],
    success_rates: Sequence[float],
    result: Optional[Mapping[str, object]] = None,
) -> str:
    """Sparkline of daily volume alongside the success-rate line."""
    lines = [
        f"volume   {sparkline(volumes)}",
        "rate     " + " ".join(f"{r * 100:5.1f}%" for r in success_rates),
    ]
    if result:
        lines.append(
            f"anomaly  {result.get('status')} "
            f"z={float(result.get('z_score', 0.0)):+.2f} "
            f"dev={float(result.get('deviation_pct', 0.0)):+.1f}%"
        )
    return "\n".join(lines)
```