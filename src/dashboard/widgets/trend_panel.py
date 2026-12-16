"""TrendPanel — 7-day sparkline trends for task execution metrics.

Renders a compact panel with one sparkline per metric:

    tasks/day, success rate, p50/p95 task duration, retry rate, KB coverage

Data comes from :mod:`src.metrics.history`, which appends one daily rollup
row per day to ``metrics/daily.jsonl``.  When fewer than
:data:`MIN_HISTORY_FOR_TREND` days of history exist the panel renders a
``no baseline`` placeholder instead of a sparkline, so the widget is still
useful (and obviously not broken) from day one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Callable, List, Optional, Sequence

from src.metrics.history import DailyRollup, HistoryStore

#: Number of days shown in the sparkline window.
WINDOW_DAYS = 7

#: Minimum number of days of history required before a trend is drawn.
MIN_HISTORY_FOR_TREND = 3

#: 8-step luminance ramp used for sparklines (index 0 == smallest value).
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"

#: Rendered when there is not enough history yet.
NO_BASELINE = "no baseline"

#: Rendered for a day inside the window that has no rollup row.
MISSING_DAY = "·"


# --------------------------------------------------------------------------- #
# formatting helpers
# --------------------------------------------------------------------------- #
def _fmt_int(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{int(round(value)):,}"


def _fmt_pct(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"{value * 100:.1f}%"


def _fmt_ms(value: Optional[float]) -> str:
    if value is None:
        return "-"
    if value >= 1000:
        return f"{value / 1000:.2f}s"
    return f"{value:.0f}ms"


def _fmt_delta_int(value: Optional[float]) -> str:
    if value is None:
        return ""
    return f"{value:+,.0f}"


def _fmt_delta_pct(value: Optional[float]) -> str:
    if value is None:
        return ""
    return f"{value * 100:+.1f}pp"


def _fmt_delta_ms(value: Optional[float]) -> str:
    if value is None:
        return ""
    return f"{value:+.0f}ms"


def sparkline(values: Sequence[Optional[float]], width: int = WINDOW_DAYS) -> str:
    """Render *values* as a sparkline of *width* cells.

    ``None`` entries (days with no rollup row) render as :data:`MISSING_DAY`
    so gaps in history stay visible.  Scaling is done against the min/max of
    the non-empty values; a flat series renders as the middle ramp step.
    """
    window = list(values)[-width:]
    window += [None] * (width - len(window))

    present = [v for v in window if v is not None]
    if not present:
        return MISSING_DAY * width

    lo, hi = min(present), max(present)
    span = hi - lo
    cells: List[str] = []
    for value in window:
        if value is None:
            cells.append(MISSING_DAY)
        elif span == 0:
            cells.append(SPARKLINE_RAMP[len(SPARKLINE_RAMP) // 2])
        else:
            idx = int(round((value - lo) / span * (len(SPARKLINE_RAMP) - 1)))
            cells.append(SPARKLINE_RAMP[max(0, min(len(SPARKLINE_RAMP) - 1, idx))])
    return "".join(cells)


# --------------------------------------------------------------------------- #
# trend model
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Trend:
    """One sparkline row in the panel."""

    key: str
    label: str
    values: Sequence[Optional[float]]
    fmt: Callable[[Optional[float]], str]
    fmt_delta: Callable[[Optional[float]], str]

    @property
    def has_baseline(self) -> bool:
        return len([v for v in self.values if v is not None]) >= MIN_HISTORY_FOR_TREND

    @property
    def spark(self) -> str:
        return sparkline(self.values) if self.has_baseline