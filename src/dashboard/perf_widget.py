```python
#!/usr/bin/env python3
"""
dashboard.py — terminal/HTML dashboard subcommand.

Adds a `dashboard` CLI subcommand that renders a four-panel widget:

  (1) throughput sparkline      — tasks/hour, last 24h
  (2) success vs. quality       — dual-line chart
  (3) top-5 task signatures     — by volume, with recipe hit-rate
  (4) knowledge base growth     — entries/day

Flags:
  --json          emit machine-readable JSON instead of the terminal widget
  --watch N       refresh the widget every N seconds (0 = off)
  --html [PATH]   also write an HTML rendering of the widget
  --width N       widget width in columns (default 78)

Usage:
  taskctl dashboard
  taskctl dashboard --watch 30
  taskctl dashboard --json | jq .panels.throughput
"""

from __future__ import annotations

import argparse
import html
import json
import shutil
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

SPARK_RAMP = " .:-=+*#%@"
BLOCKS = "▁▂▃▄▅▆▇█"
HOURS = 24
TOP_N = 5

DEFAULT_WIDTH = 78


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------


@dataclass
class Panel:
    """One rendered panel plus the raw numbers behind it."""

    title: str
    kind: str                      # sparkline | dual-line | table | growth
    body: List[str] = field(default_factory=list)
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Dashboard:
    generated_at: str
    width: int
    panels: List[Panel] = field(default_factory=list)

    def to_json(self) -> Dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "width": self.width,
            "panels": [asdict(p) for p in self.panels],
        }


# --------------------------------------------------------------------------
# data source — swap this out for the real store
# --------------------------------------------------------------------------


def load_metrics(store: Optional[Any] = None) -> Dict[str, Any]:
    """Return raw metrics for the dashboard.

    `store` may be any object exposing:
      hourly_throughput(hours) -> list[float]
      success_rate(hours)      -> list[float]
      quality_score(hours)     -> list[float]
      top_signatures(n)        -> list[dict(name, volume, hit_rate)]
      kb_growth(days)          -> list[int]
    """
    if store is not None:
        return {
            "throughput": store.hourly_throughput(HOURS),
            "success": store.success_rate(HOURS),
            "quality": store.quality_score(HOURS),
            "signatures": store.top_signatures(TOP_N),
            "kb_growth": store.kb_growth(HOURS),
        }

    # deterministic demo data so the widget is inspectable without a backend
    import math

    t = [
        max(0.0, 40 + 22 * math.sin(i / 3.1) + (i % 5) * 1.7) for i in range(HOURS)
    ]
    return {
        "throughput": t,
        "success": [0.97 - 0.05 * abs(math.sin(i / 4.0)) for i in range(HOURS)],
        "quality": [0.71 + 0.12 * math.cos(i / 5.0) for i in range(HOURS)],
        "signatures": [
            {"name": "refactor:auth-middleware", "volume": 412, "hit_rate": 0.94},
            {"name": "fix:flaky-retry-test", "volume": 355, "hit_rate": 0.81},
            {"name": "docs:api-reference", "volume": 298, "hit_rate": 0.67},
            {"name": "chore:dep-bump", "volume": 244, "hit_rate": 0.99},
            {"name": "feat:export-csv", "volume": 187, "hit_rate": 0.58},
        ],
        "kb_growth": [12 + (i * 3) % 17 + (i // 4) for i in range(HOURS)],
    }


# --------------------------------------------------------------------------
# rendering primitives
# --------------------------------------------------------------------------


def sparkline(values: Sequence[float], width: int) -> str:
    """Render a one-line sparkline, scaled to the given width."""
    if not values:
        return ""
    vals = list(values)[-width:]
    lo, hi = min(vals), max(vals)
    span = hi - lo or 1.0
    return "".join(
        BLOCKS[int((v - lo) / span * (len(BLOCKS) - 1))] for v in vals
    )


def dual_line(
    a: Sequence[float], b: Sequence[float], width: int, height: int = 8
) -> List[str]:
    """Two overlaid series, 'S' = success, 'Q' = quality."""
    if not a or not b:
        return ["(no data)"]
    a, b = list(a)[-width:], list(b)[-width:]
    grid = [[" "] * width for _ in range(height)]

    def place(series, ch):
        lo, hi = min(series), max(series)
        span = hi - lo or 1.0
        for x, v in enumerate(series):
            y = height - 1 - int((v - lo) / span * (height - 1))
            grid[y][x] = ch

    place(a, "S")
    place(b, "Q")
    return ["".join(row) for row in grid]


def bar(value: float, lo: float, hi: float, width: int) -> str:
    span = hi - lo or 1.0
    filled = int(max(0.0, min(1.0, (value - lo) / span)) * width)
    return "█" * filled + "·" * (width - filled)


# --------------------------------------------------------------------------
# panel builders
# --------------------------------------------------------------------------


def panel_throughput(m: Dict[str, Any], width: int) -> Panel:
    vals = m["throughput"]
    total = sum(vals)
    peak = max(vals) if vals else 0.0
    body = [
        sparkline(vals, width - 12),
        f"  total {total:,.0f} tasks/24h   peak {peak:,.0f}/h   "
        f"avg {total / max(1, len(vals)):,.1f}/h",
    ]
    return Panel(
        title="Throughput (tasks/hour, last 24h)",
        kind="sparkline",
        body=body,
        data={"series": vals, "total": total, "peak": peak},
    )


def panel_success_quality(m: Dict[str, Any], width: int) -> Panel:
    s, q = m["success"], m["quality"]
    chart = dual_line(s, q, width - 12)
    body = chart + [
        "  S success rate   Q quality score",
        f"  success now {s[-1]:.1%}   quality now {q[-1]:.3f}" if s and q else "",
    ]
    return Panel(
        title="Success vs. Quality",
        kind="dual-line",
        body=[line for line in body if line],
        data={"success": s, "quality": q},
    )


def panel_signatures(m: Dict[str, Any], width: int) -> Panel:
    rows = m["signatures"][:TOP_N]
    name_w = max((len(r["name"]) for r in rows), default=10