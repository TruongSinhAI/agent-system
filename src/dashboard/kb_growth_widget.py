"""Ops dashboard: knowledge-base growth widget and `kb` CLI.

Adds `KBGrowthWidget`, which renders three panels:

  (a) KB entry count sparkline over the trailing 30 days,
  (b) top-10 most-reused task recipes by `reuse_count`,
  (c) a "coverage gap" list of task_types with more than 20 daily
      occurrences and zero KB entries.

The same coverage-gap list is exposed as CSV by the CLI command
`kb gaps --min-occurrences 20`.
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, List, Protocol, Sequence, Tuple

SPARKLINE_BLOCKS = " .:-=+*#%@"
SPARKLINE_DAYS = 30
TOP_RECIPE_LIMIT = 10
DEFAULT_MIN_OCCURRENCES = 20


# --------------------------------------------------------------------------
# Data access
# --------------------------------------------------------------------------


class KBStore(Protocol):
    """Minimal store surface the widget and CLI depend on."""

    def entry_counts_by_day(self, start: date, end: date) -> List[Tuple[date, int]]: ...

    def top_recipes(self, limit: int) -> List[Tuple[str, int]]: ...

    def daily_occurrences(self, start: date, end: date) -> List[Tuple[str, int]]: ...

    def task_types_with_entries(self) -> set[str]: ...


class InMemoryKBStore:
    """Deterministic store used by tests and `--demo` runs."""

    def __init__(
        self,
        counts: Sequence[Tuple[date, int]],
        recipes: Sequence[Tuple[str, int]],
        occurrences: Sequence[Tuple[str, int]],
        covered: Iterable[str],
    ) -> None:
        self._counts = list(counts)
        self._recipes = list(recipes)
        self._occurrences = list(occurrences)
        self._covered = set(covered)

    def entry_counts_by_day(self, start: date, end: date) -> List[Tuple[date, int]]:
        return [(d, n) for d, n in self._counts if start <= d <= end]

    def top_recipes(self, limit: int) -> List[Tuple[str, int]]:
        ranked = sorted(self._recipes, key=lambda r: r[1], reverse=True)
        return ranked[:limit]

    def daily_occurrences(self, start: date, end: date) -> List[Tuple[str, int]]:
        return list(self._occurrences)

    def task_types_with_entries(self) -> set[str]:
        return set(self._covered)


# --------------------------------------------------------------------------
# Coverage gaps
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CoverageGap:
    task_type: str
    daily_occurrences: int
    kb_entries: int = 0


def coverage_gaps(
    store: KBStore,
    start: date,
    end: date,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
) -> List[CoverageGap]:
    """task_types with > min_occurrences daily occurrences and 0 KB entries."""
    covered = store.task_types_with_entries()
    gaps = [
        CoverageGap(task_type=tt, daily_occurrences=n)
        for tt, n in store.daily_occurrences(start, end)
        if n > min_occurrences and tt not in covered
    ]
    gaps.sort(key=lambda g: (-g.daily_occurrences, g.task_type))
    return gaps


def gaps_as_csv(gaps: Sequence[CoverageGap]) -> str:
    lines = []
    buf = []
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["task_type", "daily_occurrences", "kb_entries"])
    for g in gaps:
        writer.writerow([g.task_type, g.daily_occurrences, g.kb_entries])
    lines.extend(buf)
    return "".join(lines)


# --------------------------------------------------------------------------
# Widget
# --------------------------------------------------------------------------


def sparkline(values: Sequence[int], width: int = SPARKLINE_DAYS) -> str:
    if not values:
        return ""
    values = list(values)[-width:]
    lo, hi = min(values), max(values)
    span = hi - lo
    out = []
    for v in values:
        if span == 0:
            idx = len(SPARKLINE_BLOCKS) // 2
        else:
            idx = round((v - lo) / span * (len(SPARKLINE_BLOCKS) - 1))
        out.append(SPARKLINE_BLOCKS[idx])
    return "".join(out)


class KBGrowthWidget:
    """Ops dashboard widget: KB growth, top recipes, coverage gaps."""

    title = "Knowledge Base Growth"

    def __init__(
        self,
        store: KBStore,
        days: int = SPARKLINE_DAYS,
        min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
        top_limit: int = TOP_RECIPE_LIMIT,
    ) -> None:
        self.store = store
        self.days = days
        self.min_occurrences = min_occurrences
        self.top_limit = top_limit

    def _window(self) -> Tuple[date, date]:
        end = date.today()
        return end - timedelta(days=self.days - 1), end

    # -- panel (a) -------------------------------------------------------
    def entry_count_sparkline(self) -> str:
        start, end = self._window()
        series = self.store.entry_counts_by_day(start, end)
        return sparkline([n for _, n in series])

    # -- panel (b) -------------------------------------------------------
    def top_recipes(self) -> List[Tuple[str, int]]:
        return self.store.top_recipes(self.top_limit)

    # -- panel (c) -------------------------------------------------------
    def gaps(self) -> List[CoverageGap]:
        start, end = self._window()
        return coverage_gaps(self.store, start, end, self.min_occurrences)

    # -- rendering -------------------------------------------------------
    def render(self) -> str:
        start, end = self._window()
        lines = [self.title, "=" * len(self.title), ""]

        lines.append(f"(a) KB entries, {start.isoformat()}..{end.isoformat()}")
        spark = self.entry_count_sparkline()
        lines.append(f"    {spark if spark else '(no data)'}")
        lines.append("")

        lines.append(f"(b) Top {self.top_limit} recipes by reuse_count")
        recipes = self.top_recipes()
        if recipes:
            width = max(len(name) for name, _ in recipes)
            for name, count in recipes:
                lines.append(f"    {name.ljust(width)}  {count:>6}")
        else:
            lines.append("    (no recipes)")
        lines.append("")

        lines.append(
            f"(c) Coverage gaps: >{self.min_occurrences} daily occurrences, 0 KB entries"
        )
        gaps = self.gaps()
        if gaps:
            width = max(len(g.task_type) for g in gaps)
            for g in gaps:
                lines.append(
                    f"    {g.task_type.ljust(width)}  {g.daily_occurrences:>6} runs/day"
                )
        else:
            lines.append("    (none)")
        lines.append("")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="kb", description="Knowledge base tooling")
    sub = parser.add_subparsers(dest="command", required=True)

    gaps = sub.add_parser("gaps", help="print coverage gaps as CSV")
    gaps.add_argument(
        "--min-occurrences",
        type=int,
        default=DEFAULT_MIN_OCCURRENCES,
        help="emit task_types with more than this many daily occurrences "
        "(default: %(default)s)",
    )
    gaps.add_argument("--days", type=int, default=SPARKLINE_DAYS)
    gaps.add_argument("--csv", action="store_true", help="force CSV on stdout")
    return parser


def main(argv: Sequence[str