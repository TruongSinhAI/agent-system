```python
#!/usr/bin/env python3
"""syslearn — self-learning task/KB telemetry CLI.

Implements:

    syslearn report [--days 7] [--json]
        Prints a five-part operational digest:
          (1) top 10 task types by volume + avg duration / p95 duration
          (2) top 10 KB entries by hit_count + entries never retrieved
          (3) friction points ranked by frequency, with candidate rule text
          (4) knowledge growth curve: entries added/week + dedup rate
          (5) a one-line "best next action"

    syslearn digest --channel slack
        Backing flag for the daily 09:00 job: posts the same summary to Slack.

Storage layout (defaults, overridable via --db / SYSLEARN_DB):

    <db>/tasks.jsonl      one JSON object per completed task
    <db>/kb.jsonl         one JSON object per knowledge-base entry
    <db>/friction.jsonl   one JSON object per friction observation
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

DB_DEFAULT = Path(os.environ.get("SYSLEARN_DB", Path.home() / ".syslearn"))
TOP_N = 10
DEDUP_WINDOW_DAYS = 14


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #
def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                print(f"warn: {path}:{lineno}: skipping malformed JSON", file=sys.stderr)
    return out


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _within(rows: Iterable[Dict[str, Any]], cutoff: datetime, key: str = "ts") -> List[Dict[str, Any]]:
    kept = []
    for row in rows:
        ts = _parse_ts(row.get(key))
        if ts and ts >= cutoff:
            kept.append(row)
    return kept


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
def _p95(values: List[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    idx = 0.95 * (len(ordered) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


def task_type_stats(tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """(1) top 10 task types by volume with avg + p95 duration."""
    buckets: Dict[str, List[float]] = defaultdict(list)
    for t in tasks:
        kind = t.get("task_type") or t.get("type") or "unknown"
        dur = t.get("duration_s") or t.get("duration")
        if dur is None:
            continue
        try:
            buckets[str(kind)].append(float(dur))
        except (TypeError, ValueError):
            continue
    rows = [
        {
            "task_type": kind,
            "count": len(durs),
            "avg_s": round(statistics.fmean(durs), 2),
            "p95_s": round(_p95(durs), 2),
        }
        for kind, durs in buckets.items()
    ]
    rows.sort(key=lambda r: (-r["count"], r["task_type"]))
    return rows[:TOP_N]


def kb_stats(kb: List[Dict[str, Any]]) -> Dict[str, Any]:
    """(2) top 10 KB entries by hit_count + entries never retrieved."""
    scored = []
    for e in kb:
        hits = int(e.get("hit_count") or 0)
        scored.append(
            {
                "id": e.get("id"),
                "title": e.get("title") or e.get("slug") or "<untitled>",
                "hit_count": hits,
                "last_hit": e.get("last_hit"),
            }
        )
    scored.sort(key=lambda r: (-r["hit_count"], str(r["id"])))
    return {
        "top": scored[:TOP_N],
        "never_retrieved": [r for r in scored if r["hit_count"] == 0],
        "total": len(kb),
    }


def friction_stats(friction: List[Dict[str, Any]], kb_titles: set) -> List[Dict[str, Any]]:
    """(3) friction points ranked by frequency, with candidate rule text."""
    buckets: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"count": 0, "examples": [], "task_types": Counter()}
    )
    for f in friction:
        key = (f.get("kind") or f.get("friction") or "unclassified").strip() or "unclassified"
        b = buckets[key]
        b["count"] += 1
        if f.get("note") and len(b["examples"]) < 3:
            b["examples"].append(f["note"])
        if f.get("task_type"):
            b["task_types"][f["task_type"]] += 1

    rows = []
    for key, b in buckets.items():
        top_type = b["task_types"].most_common(1)[0][0] if b["task_types"] else "any"
        rows.append(
            {
                "friction": key,
                "count": b["count"],
                "examples": b["examples"],
                "candidate_rule": _rule_text(key, top_type, b["count"]),
            }
        )
    rows.sort(key=lambda r: (-r["count"], r["friction"]))
    return rows


def _rule_text(kind: str, task_type: str, count: int) -> str:
    return (
        f"RULE: when task_type={task_type} and friction={kind}, "
        f"pre-check the KB for a matching entry before starting; "
        f"observed {count}x in window — promote to a standing checklist item."
    )


def growth_curve(kb: List[Dict[str, Any]], weeks: int = 8) -> Dict[str, Any]:
    """(4) knowledge growth: entries added/week + dedup rate."""
    now = datetime.now(tz=timezone.utc)
    added: Counter = Counter()
    dupes = 0
    seen: Dict[str, datetime] = {}
    for e in kb:
        ts = _parse_ts(e.get("created_at") or e.get("ts"))
        if not ts:
            continue
        week = (now - ts).days // 7
        if 0 <= week < weeks:
            added[week] += 1
        norm = (e.get("title") or "").strip().lower()
        if norm:
            prev = seen.get(norm)
            if prev and abs((ts - prev).days) <= DEDUP_WINDOW_DAYS:
                dupes += 1
            seen[norm] = ts
    total = sum(added.values()) or 1
    return {
        "weeks": weeks,
        "per_week": [added.get(w, 0) for w in range(weeks)],
        "added_total": sum(added.values()),
        "avg_per_week": round(sum(added.values()) / weeks, 2),
        "dedup_rate": round(dupes / total, 4),
        "dupes": dupes,
    }


def best_next_action(
    tasks: List[Dict[str, Any]], kb: Dict[str, Any], frictions: List[Dict[str, Any]]
)