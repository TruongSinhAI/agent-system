```python
"""kb — knowledge-base CLI and dashboard widgets.

Adds:
  * `kb report [--window 7d]` — growth / usage report
  * `--json` machine-readable output
  * `kb_growth` dashboard widget (cumulative entries + retrieval hit rate over time)
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence

WINDOW_UNITS = {"d": "days", "w": "weeks", "m": "months"}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    kb_id: str
    playbook_id: str
    created_at: datetime
    retired_at: Optional[datetime] = None


@dataclass
class Task:
    task_id: str
    started_at: datetime
    playbook_retrieved: Optional[str] = None
    playbook_followed: bool = False
    latency_ms: Optional[float] = None
    tokens: Optional[int] = None


@dataclass
class Snapshot:
    """Immutable view of the KB supplied by the store layer."""

    entries: Sequence[Entry]
    tasks: Sequence[Task]
    use_counts: Dict[str, int] = field(default_factory=dict)
    non_playbook_latency_ms: Sequence[float] = ()
    non_playbook_tokens: Sequence[int] = ()


# --------------------------------------------------------------------------- #
# Window parsing
# --------------------------------------------------------------------------- #
def parse_window(spec: str, now: Optional[datetime] = None) -> timedelta:
    """Parse `7d`, `2w`, `3m`, or a bare integer (days)."""
    now = now or datetime.now(timezone.utc)
    spec = (spec or "7d").strip().lower()
    if spec.endswith(tuple(WINDOW_UNITS)):
        amount, unit = int(spec[:-1]), WINDOW_UNITS[spec[-1]]
    else:
        amount, unit = int(spec), "days"
    if amount <= 0:
        raise ValueError(f"window must be positive: {spec!r}")
    return timedelta(**{unit: amount})


# --------------------------------------------------------------------------- #
# Report computation
# --------------------------------------------------------------------------- #
def compute_report(snap: Snapshot, window: timedelta, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    cutoff = now - window

    total_entries = len(snap.entries)
    added = sum(1 for e in snap.entries if e.created_at >= cutoff)
    retired = sum(1 for e in snap.entries if e.retired_at is not None and e.retired_at >= cutoff)

    top = sorted(snap.use_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]

    tasks = list(snap.tasks)
    retrieved = [t for t in tasks if t.playbook_retrieved]
    followed = [t for t in tasks if t.playbook_followed]

    hit_rate = (len(retrieved) / len(tasks) * 100.0) if tasks else 0.0
    follow_rate = (len(followed) / len(tasks) * 100.0) if tasks else 0.0

    pb_lat = [t.latency_ms for t in retrieved if t.latency_ms is not None]
    pb_tok = [t.tokens for t in retrieved if t.tokens is not None]

    med_lat = statistics.median(pb_lat) if pb_lat else None
    med_tok = statistics.median(pb_tok) if pb_tok else None
    base_lat = statistics.median(snap.non_playbook_latency_ms) if snap.non_playbook_latency_ms else None
    base_tok = statistics.median(snap.non_playbook_tokens) if snap.non_playbook_tokens else None

    return {
        "window": str(window),
        "generated_at": now.isoformat(),
        "entries": {
            "total": total_entries,
            "added": added,
            "retired": retired,
            "net": added - retired,
        },
        "top_playbooks": [{"playbook_id": pid, "use_count": n} for pid, n in top],
        "retrieval": {
            "tasks": len(tasks),
            "retrieved": len(retrieved),
            "hit_rate_pct": round(hit_rate, 1),
            "follow_rate_pct": round(follow_rate, 1),
        },
        "savings": {
            "median_latency_ms_playbook": med_lat,
            "median_latency_ms_baseline": base_lat,
            "median_latency_ms_delta": (med_lat - base_lat) if med_lat is not None and base_lat is not None else None,
            "median_tokens_playbook": med_tok,
            "median_tokens_baseline": base_tok,
            "median_tokens_delta": (med_tok - base_tok) if med_tok is not None and base_tok is not None else None,
        },
    }


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def render_text(r: Dict[str, Any]) -> str:
    e, ret, s = r["entries"], r["retrieval"], r["savings"]
    out: List[str] = []
    out.append(f"kb report  (window: {r['window']}, generated {r['generated_at']})")
    out.append("=" * 60)
    out.append(f"Total entries        : {e['total']}")
    out.append(f"Added this window    : {e['added']}")
    out.append(f"Retired this window  : {e['retired']}")
    out.append(f"Net growth           : {e['net']:+d}")
    out.append("")
    out.append("Top 10 playbooks by use_count")
    out.append("-" * 60)
    if r["top_playbooks"]:
        for i, pb in enumerate(r["top_playbooks"], 1):
            out.append(f"{i:>2}. {pb['playbook_id']:<40} {pb['use_count']:>8}")
    else:
        out.append("     (no playbook usage recorded)")
    out.append("")
    out.append("Retrieval")
    out.append("-" * 60)
    out.append(f"Tasks evaluated      : {ret['tasks']}")
    out.append(f"Hit rate             : {ret['hit_rate_pct']}%  "
               f"({ret['retrieved']}/{ret['tasks']} retrieved a playbook)")
    out.append(f"Follow rate          : {ret['follow_rate_pct']}%")
    out.append("")
    out.append("Savings vs. non-playbook tasks (median)")
    out.append("-" * 60)

    def _fmt(v, unit, sign=True):
        if v is None:
            return "n/a"
        return f"{v:+.{1}f}{unit}" if sign else f"{v:.1f}{unit}"

    out.append(f"Latency  playbook: {_fmt(s['median_latency_ms_playbook'], 'ms', False)}  "
               f"baseline: {_fmt(s['median_latency_ms_baseline'], 'ms', False)}  "
               f"delta: {_fmt(s['median_latency_ms_delta'], 'ms')}")
    out.append(f"Tokens   playbook: {_fmt(s['median_tokens_playbook'], '', False)}  "
               f"baseline: {_fmt(s['median_tokens_baseline'], '', False)}  "
               f"delta: {_fmt(s['median_tokens_delta'], '')}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Dashboard widget
# --------------------------------------------------------------------------- #
WIDGET_SLOTS = ("kb_growth", "kb_hot_playbooks", "kb_recent_retirements")


def kb_growth_widget(snap: Snapshot, days: int = 30, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Cumulative entry count and retrieval hit rate, bucketed per day."""
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=days)

    buckets