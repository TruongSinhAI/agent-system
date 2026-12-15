```python
"""success-trend dashboard widget.

Renders a 7-day rolling success-rate sparkline alongside a second series for
the near-miss rate, and raises a silent-degradation flag when the success rate
is 100% while the near-miss rate exceeds 5%.

CLI usage:
    dashboard --widget success-trend
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Iterable, List, Optional, Sequence

WINDOW_DAYS = 7
NEAR_MISS_THRESHOLD = 5.0
SPARKLINE_GLYPHS = " .:-=+*#%@"


@dataclass(frozen=True)
class DayMetric:
    day: date
    success_rate: float
    near_miss_rate: float


@dataclass
class SuccessTrendWidget:
    """7-day rolling success-rate sparkline plus near-miss rate series."""

    title: str = "Success Trend (7d)"
    window_days: int = WINDOW_DAYS
    near_miss_threshold: float = NEAR_MISS_THRESHOLD
    metrics: Sequence[DayMetric] = field(default_factory=list)

    # -- series extraction -------------------------------------------------
    def success_series(self) -> List[float]:
        return [m.success_rate for m in self._window()]

    def near_miss_series(self) -> List[float]:
        return [m.near_miss_rate for m in self._window()]

    def _window(self) -> List[DayMetric]:
        ordered = sorted(self.metrics, key=lambda m: m.day)
        return ordered[-self.window_days :]

    # -- rendering ----------------------------------------------------------
    def sparkline(self, series: Sequence[float], low: float = 0.0, high: float = 100.0) -> str:
        span = high - low
        if span <= 0:
            return SPARKLINE_GLYPHS[0] * len(series)
        glyphs = []
        for value in series:
            clamped = min(max(value, low), high)
            index = int((clamped - low) / span * (len(SPARKLINE_GLYPHS) - 1))
            glyphs.append(SPARKLINE_GLYPHS[index])
        return "".join(glyphs)

    def silent_degradation(self) -> bool:
        """True when success rate is 100% but near-miss rate exceeds 5%."""
        series = self.near_miss_series()
        if not series:
            return False
        latest_success = self.success_series()[-1]
        latest_near_miss = series[-1]
        return latest_success >= 100.0 and latest_near_miss > self.near_miss_threshold

    def render(self) -> str:
        window = self._window()
        if not window:
            return f"{self.title}\n  no data\n"

        success_line = self.sparkline(self.success_series())
        near_miss_line = self.sparkline(self.near_miss_series(), low=0.0, high=25.0)

        lines = [
            self.title,
            f"  success-rate : {success_line}  ({self.success_series()[-1]:.2f}%)",
            f"  near-miss    : {near_miss_line}  ({self.near_miss_series()[-1]:.2f}%)",
        ]
        if self.silent_degradation():
            lines.append(
                "  [RED FLAG] silent degradation: success rate 100% "
                f"but near-miss rate {self.near_miss_series()[-1]:.2f}% "
                f"> {self.near_miss_threshold:.2f}%"
            )
        return "\n".join(lines) + "\n"


# -- registry ---------------------------------------------------------------

WIDGET_NAME = "success-trend"


def build(metrics: Optional[Iterable[DayMetric]] = None) -> SuccessTrendWidget:
    return SuccessTrendWidget(metrics=list(metrics or []))


def register(registry: dict) -> None:
    """Register this widget in src/dashboard/registry.py's WIDGETS mapping."""
    registry[WIDGET_NAME] = build


# -- CLI --------------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--widget",
        action="append",
        choices=[WIDGET_NAME],
        help="dashboard widget to render (repeatable)",
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="dashboard")
    add_arguments(parser)
    args = parser.parse_args(argv)

    selected = args.widget or []
    if WIDGET_NAME not in selected:
        return 0

    print(build().render())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```