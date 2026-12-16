"""Signal Density dashboard widget.

Renders three panels:

1. **Knowledge growth sparkline** — entries added vs. pruned per day.
2. **Task-pattern heatmap** — top 20 intents by frequency over the last 7 days.
3. **Cost-per-task trend line** — daily mean cost per completed task.

Exposure:

    dashboard.add_widget('signal_density', SuccessSignalWidget())

Headless rendering:

    python report.py --widget signal_density
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

WIDGET_NAME = "signal_density"
SPARKLINE_CHARS = " .:-=+*#%@"
HEATMAP_RAMP = " .:-=+*#%@"
HEATMAP_DAYS = 7
HEATMAP_INTENTS = 20
TREND_WINDOW_DAYS = 30


# --------------------------------------------------------------------------
# Data containers
# --------------------------------------------------------------------------


@dataclass
class KnowledgeEvent:
    day: date
    added: int = 0
    pruned: int = 0


@dataclass
class TaskRecord:
    day: date
    intent: str
    cost: float = 0.0
    completed: bool = True


@dataclass
class SignalDensityData:
    knowledge: List[KnowledgeEvent] = field(default_factory=list)
    tasks: List[TaskRecord] = field(default_factory=list)

    @classmethod
    def from_rows(
        cls,
        knowledge_rows: Iterable[Tuple[date, int, int]] = (),
        task_rows: Iterable[Tuple[date, str, float]] = (),
    ) -> "SignalDensityData":
        return cls(
            knowledge=[KnowledgeEvent(day=d, added=a, pruned=p) for d, a, p in knowledge_rows],
            tasks=[TaskRecord(day=d, intent=i, cost=c) for d, i, c in task_rows],
        )


# --------------------------------------------------------------------------
# Panel builders
# --------------------------------------------------------------------------


def _scale(values: Sequence[float], width: int) -> List[str]:
    if not values:
        return [SPARKLINE_CHARS[0]] * width
    lo, hi = min(values), max(values)
    span = hi - lo or 1.0
    out = []
    for v in values:
        idx = int(round((v - lo) / span * (len(SPARKLINE_CHARS) - 1)))
        out.append(SPARKLINE_CHARS[max(0, min(len(SPARKLINE_CHARS) - 1, idx))])
    return "".join(out)


def knowledge_sparkline(data: SignalDensityData, days: int = 14) -> str:
    """Added-vs-pruned sparkline, one character per day."""
    by_day: Dict[date, KnowledgeEvent] = {e.day: e for e in data.knowledge}
    today = max((e.day for e in data.knowledge), default=date.today())
    window = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    added = [by_day[d].added if d in by_day else 0 for d in window]
    pruned = [by_day[d].pruned if d in by_day else 0 for d in window]
    net = [a - p for a, p in zip(added, pruned)]
    lines = [
        f"added  {_scale(added, days)}",
        f"pruned {_scale(pruned, days)}",
        f"net    {_scale(net, days)}",
    ]
    lines.append(f"       {window[0].isoformat()}..{window[-1].isoformat()}")
    return "\n".join(lines)


def task_pattern_heatmap(data: SignalDensityData) -> str:
    """Top 20 intents by frequency, bucketed by day over the last 7 days."""
    today = max((t.day for t in data.tasks), default=date.today())
    days = [today - timedelta(days=i) for i in range(HEATMAP_DAYS - 1, -1, -1)]
    counts: Dict[str, Counter] = defaultdict(Counter)
    for t in data.tasks:
        counts[t.intent][t.day] += 1
    ranked = sorted(counts.items(), key=lambda kv: -sum(kv[1].values()))[:HEATMAP_INTENTS]
    if not ranked:
        return "task-pattern heatmap: no tasks recorded"
    peak = max((c[d] for _, c in ranked for d in days), default=0) or 1
    header = "intent".ljust(24) + "".join(d.strftime("%a")[:2].rjust(4) for d in days)
    rows = [header, "-" * len(header)]
    for intent, c in ranked:
        cells = "".join(
            HEATMAP_RAMP[min(len(HEATMAP_RAMP) - 1, int(c[d] / peak * (len(HEATMAP_RAMP) - 1)))].rjust(4)
            for d in days
        )
        rows.append(intent[:24].ljust(24) + cells)
    rows.append(f"peak/day={peak}")
    return "\n".join(rows)


def cost_per_task_trend(data: SignalDensityData, days: int = TREND_WINDOW_DAYS) -> str:
    """Daily mean cost per completed task."""
    today = max((t.day for t in data.tasks), default=date.today())
    window = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    totals: Dict[date, List[float]] = defaultdict(list)
    for t in data.tasks:
        if t.completed:
            totals[t.day].append(t.cost)
    series = [sum(totals[d]) / len(totals[d]) if totals.get(d) else 0.0 for d in window]
    return "\n".join(
        [
            f"cost/task {_scale(series, days)}",
            f"         {window[0].isoformat()}..{window[-1].isoformat()}",
            f"         peak={max(series):.4f} mean={sum(series) / len(series):.4f}",
        ]
    )


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------


class SuccessSignalWidget:
    """Dashboard widget aggregating the three signal-density panels."""

    name = WIDGET_NAME
    title = "Signal Density"

    def __init__(self, data: Optional[SignalDensityData] = None) -> None:
        self.data = data or SignalDensityData()

    def render(self) -> str:
        blocks = [
            self.title,
            "=" * len(self.title),
            "[knowledge growth]",
            knowledge_sparkline(self.data),
            "",
            "[task-pattern heatmap]",
            task_pattern_heatmap(self.data),
            "",
            "[cost-per-task trend]",
            cost_per_task_trend(self.data),
        ]
        return "\n".join(blocks)

    def __call__(self) -> str:
        return self.render()


# --------------------------------------------------------------------------
# Headless CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="report", description="Render dashboard widgets headless.")
    parser.add_argument("--widget", default=WIDGET_NAME, choices=[WIDGET_NAME], help="Widget to render.")
    parser.add_argument("--out", help="Write output to this path instead of stdout.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    text = SuccessSignalWidget().render()
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())