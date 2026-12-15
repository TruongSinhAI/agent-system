```python
"""CLI command: `kb-stats` — knowledge-base usage statistics.

Usage:
    kb-stats [--window 7d] [--json] [--fail-on-empty]

Prints a table with:
  * total entries in the KB
  * entries added in the window
  * entries used in the window
  * top-10 most-reused patterns
  * cache-hit rate of KB lookups
  * stale entries (>30d unused)

`--json` emits the same data as JSON. `--fail-on-empty` exits 1 when the KB
contains 0 entries (intended for CI gates).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

STALE_AFTER = timedelta(days=30)
TOP_N = 10

_WINDOW_UNITS = {
    "d": "days",
    "w": "weeks",
    "m": "months",
    "h": "hours",
}


# --------------------------------------------------------------------------
# Window parsing
# --------------------------------------------------------------------------
def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as '7d', '2w', '30d', '12h'."""
    spec = (spec or "").strip().lower()
    if not spec:
        raise ValueError("empty window spec")
    unit = spec[-1]
    if unit not in _WINDOW_UNITS:
        raise ValueError(
            f"invalid window {spec!r}: expected a number followed by "
            f"one of {', '.join(sorted(_WINDOW_UNITS))}"
        )
    try:
        amount = int(spec[:-1])
    except ValueError:
        raise ValueError(f"invalid window {spec!r}: bad magnitude") from None
    if amount <= 0:
        raise ValueError(f"invalid window {spec!r}: must be positive")
    return timedelta(**{_WINDOW_UNITS[unit]: amount})


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class KBEntry:
    key: str
    pattern: str
    created_at: datetime
    last_used_at: Optional[datetime] = None
    use_count: int = 0


@dataclass
class KBStats:
    total_entries: int = 0
    added_in_window: int = 0
    used_in_window: int = 0
    top_patterns: List[Dict[str, Any]] = field(default_factory=list)
    cache_hits: int = 0
    cache_misses: int = 0
    stale_entries: int = 0
    window: str = "7d"

    @property
    def cache_hit_rate(self) -> Optional[float]:
        lookups = self.cache_hits + self.cache_misses
        if lookups == 0:
            return None
        return self.cache_hits / lookups

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window": self.window,
            "total_entries": self.total_entries,
            "added_in_window": self.added_in_window,
            "used_in_window": self.used_in_window,
            "top_patterns": self.top_patterns,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cache_hit_rate": self.cache_hit_rate,
            "stale_entries": self.stale_entries,
        }


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------
def compute_stats(
    entries: Iterable[KBEntry],
    window: timedelta,
    *,
    now: Optional[datetime] = None,
    window_label: str = "7d",
    cache_hits: int = 0,
    cache_misses: int = 0,
) -> KBStats:
    now = now or datetime.now(timezone.utc)
    cutoff = now - window
    stale_cutoff = now - STALE_AFTER

    total = 0
    added = 0
    used = 0
    stale = 0
    counts: Dict[str, int] = {}

    for entry in entries:
        total += 1
        if entry.created_at >= cutoff:
            added += 1
        if entry.last_used_at is not None and entry.last_used_at >= cutoff:
            used += 1
        if entry.last_used_at is None or entry.last_used_at < stale_cutoff:
            stale += 1
        if entry.use_count:
            counts[entry.pattern] = counts.get(entry.pattern, 0) + entry.use_count

    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]
    return KBStats(
        total_entries=total,
        added_in_window=added,
        used_in_window=used,
        top_patterns=[{"pattern": p, "uses": c} for p, c in top],
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        stale_entries=stale,
        window=window_label,
    )


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
def render_table(stats: KBStats) -> str:
    hit_rate = stats.cache_hit_rate
    hit_rate_s = "n/a" if hit_rate is None else f"{hit_rate * 100:.1f}%"

    rows = [
        ("Total entries", str(stats.total_entries)),
        (f"Added in window ({stats.window})", str(stats.added_in_window)),
        (f"Used in window ({stats.window})", str(stats.used_in_window)),
        ("Cache-hit rate", hit_rate_s),
        (f"Stale entries (>{STALE_AFTER.days}d unused)", str(stats.stale_entries)),
    ]
    width = max(len(label) for label, _ in rows) + 2

    lines = [f"KB stats (window: {stats.window})", ""]
    lines += [f"  {label.ljust(width)}{value}" for label, value in rows]

    lines.append("")
    if stats.top_patterns:
        lines.append(f"  Top {len(stats.top_patterns)} most-reused patterns")
        name_w = max(len("pattern"), *(len(p["pattern"]) for p in stats.top_patterns)) + 2
        lines.append(f"    {'pattern'.ljust(name_w)}uses")
        for item in stats.top_patterns:
            lines.append(f"    {item['pattern'].ljust(name_w)}{item['uses']}")
    else:
        lines.append("  Top most-reused patterns: none")

    return "\n".join(lines)


# --------------------------------------------------------------------------
# Command
# --------------------------------------------------------------------------
def build_parser(subparsers: Optional[argparse._SubParsersAction] = None) -> argparse.ArgumentParser:
    parent = subparsers is not None
    parser = (
        subparsers.add_parser(
            "kb-stats",
            help="print knowledge-base usage statistics",
            description="Print KB usage statistics as a table or JSON.",
        )
        if parent
        else argparse.ArgumentParser(
            prog="kb-stats",
            description="Print KB usage statistics as a table or JSON.",
        )
    )
    parser.add_argument(
        "--window",
        default="7d",
        help="reporting window, e.g. 7d, 2w, 12h (default: 7d)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="emit JSON instead of a table",
    )
    parser.add_argument(
        "--fail-on-empty",
        action="store_true",
        help="exit 1 when the KB has 0 entries (for CI)",
    )
    return parser


def run(
    args: argparse.Namespace,
    entries: Iterable[KBEntry],
    *,
    cache_hits: int = 0,
    cache_misses: int = 0,
    now: Optional[datetime] = None,
    stdout=None,
) -> int:
    try:
        window = parse_window(args.window)
    except ValueError as exc:
        print(f"kb-stats: {exc}", file=sys.stderr)
        return 2

    stats = compute_stats(
        entries,
        window,
        now=now,
        window_label=args.window,
        cache_hits=cache_hits,
        cache_misses=cache_misses,
    )

    out = stdout or sys.stdout
    if args.as_json:
        print(json.dumps(stats.to_dict(), indent=2), file=out)
    else:
        print(render_table(stats), file=out)

    if args.fail_on_empty