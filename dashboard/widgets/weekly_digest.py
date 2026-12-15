```python
"""weekly-digest widget

Renders four panels as markdown and appends them to reports/digests/YYYY-WW.md.

Panels:
  1. Task volume trend vs the 1263/day baseline
  2. Near-miss rate by task_type (telemetry/near_misses.jsonl)
  3. KB growth, top 5 tags, zero-hit entries flagged stale
  4. Top 3 recurring patterns from the highest hit_count KB entries
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

BASELINE_TASKS_PER_DAY = 1263
NEAR_MISS_LOG = Path("telemetry/near_misses.jsonl")
DIGEST_DIR = Path("reports/digests")
STALE_AFTER_DAYS = 30


def _iso_week(d: date) -> str:
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def _pct(part: float, whole: float) -> float:
    return 0.0 if not whole else round(100.0 * part / whole, 1)


# --- Panel 1 -------------------------------------------------------------

def panel_task_volume(daily_counts: Mapping[str, int]) -> str:
    """Trend of tasks/day against the 1263/day baseline."""
    if not daily_counts:
        return "## 1. Task volume\n\n_No task volume data for this period._\n"

    days = sorted(daily_counts)
    values = [daily_counts[d] for d in days]
    total = sum(values)
    mean = total / len(values)
    delta = mean - BASELINE_TASKS_PER_DAY
    direction = "above" if delta > 0 else ("below" if delta < 0 else "at")

    lines = [
        "## 1. Task volume trend",
        "",
        f"Baseline: {BASELINE_TASKS_PER_DAY}/day · "
        f"mean: {mean:.0f}/day ({direction} baseline by {abs(delta):.0f}/day, "
        f"{_pct(mean, BASELINE_TASKS_PER_DAY)}% of baseline)",
        "",
        "| date | tasks | vs baseline |",
        "| --- | --- | --- |",
    ]
    for d, v in zip(days, values):
        lines.append(f"| {d} | {v} | {v - BASELINE_TASKS_PER_DAY:+d} |")
    lines.append("")
    return "\n".join(lines)


# --- Panel 2 -------------------------------------------------------------

def panel_near_misses(
    records: Iterable[Mapping[str, Any]],
    tasks_by_type: Mapping[str, int],
) -> str:
    """Near-miss rate per task_type."""
    counts: Counter[str] = Counter()
    for rec in records:
        task_type = rec.get("task_type")
        if task_type:
            counts[str(task_type)] += 1

    lines = ["## 2. Near-miss rate by task_type", ""]
    if not counts:
        lines.append(f"_No records in {NEAR_MISS_LOG}._")
        lines.append("")
        return "\n".join(lines)

    lines += [
        "| task_type | near misses | tasks | rate |",
        "| --- | --- | --- | --- |",
    ]
    for task_type, n in counts.most_common():
        tasks = tasks_by_type.get(task_type, 0)
        rate = f"{_pct(n, tasks)}%" if tasks else "n/a"
        lines.append(f"| {task_type} | {n} | {tasks} | {rate} |")
    lines.append("")
    return "\n".join(lines)


# --- Panel 3 -------------------------------------------------------------

def panel_kb_growth(
    entries: Iterable[Mapping[str, Any]],
    as_of: date,
) -> tuple[str, list[Mapping[str, Any]]]:
    """KB growth, top 5 tags, and zero-hit entries flagged stale."""
    entries = list(entries)
    tag_counts: Counter[str] = Counter()
    zero_hit: list[Mapping[str, Any]] = []

    for entry in entries:
        for tag in entry.get("tags", []) or []:
            tag_counts[str(tag)] += 1
        if not entry.get("hit_count"):
            last = entry.get("last_hit")
            age = None
            if isinstance(last, str):
                try:
                    age = (as_of - datetime.fromisoformat(last).date()).days
                except ValueError:
                    age = None
            zero_hit.append({**entry, "_age_days": age})

    lines = [
        "## 3. KB growth",
        "",
        f"Entries: {len(entries)} · zero-hit: {len(zero_hit)}",
        "",
        "### Top 5 tags",
        "",
    ]
    if tag_counts:
        lines += ["| tag | entries |", "| --- | --- |"]
        lines += [f"| {tag} | {n} |" for tag, n in tag_counts.most_common(5)]
    else:
        lines.append("_No tagged entries._")

    lines += ["", "### Zero-hit entries (stale)", ""]
    if zero_hit:
        lines += ["| id | title | last hit | age (days) |", "| --- | --- | --- | --- |"]
        for entry in zero_hit:
            age = entry["_age_days"]
            flag = " **STALE**" if age is not None and age > STALE_AFTER_DAYS else ""
            lines.append(
                f"| {entry.get('id', '?')} | {entry.get('title', '?')} | "
                f"{entry.get('last_hit', 'never')} | {age if age is not None else 'n/a'}{flag} |"
            )
    else:
        lines.append("_No zero-hit entries._")
    lines.append("")
    return "\n".join(lines), zero_hit


# --- Panel 4 -------------------------------------------------------------

def panel_recurring_patterns(entries: Iterable[Mapping[str, Any]]) -> str:
    """Top 3 recurring patterns from the highest hit_count KB entries."""
    ranked = sorted(
        entries,
        key=lambda e: (e.get("hit_count") or 0),
        reverse=True,
    )[:3]

    lines = ["## 4. Top 3 recurring patterns", ""]
    if not ranked:
        lines.append("_No KB entries with hit counts._")
        lines.append("")
        return "\n".join(lines)

    for i, entry in enumerate(ranked, 1):
        tags = ", ".join(str(t) for t in entry.get("tags", []) or []) or "untagged"
        lines.append(
            f"{i}. **{entry.get('title', 'untitled')}** — "
            f"{entry.get('hit_count') or 0} hits · tags: {tags}"
        )
    lines.append("")
    return "\n".join(lines)


# --- Widget --------------------------------------------------------------

def render_digest(
    daily_counts: Mapping[str, int],
    near_miss_records: Iterable[Mapping[str, Any]],
    tasks_by_type: Mapping[str, int],
    kb_entries: Iterable[Mapping[str, Any]],
    as_of: date | None = None,
) -> str:
    as_of = as_of or datetime.now(timezone.utc).date()
    kb_entries = list(kb_entries)

    sections = [
        f"# Weekly