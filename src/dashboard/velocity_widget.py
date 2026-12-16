# Leverage Dashboard

`status --dashboard` renders a four-panel leverage report. Snapshots are appended to
`dashboard/history.jsonl` on every render so week-over-week deltas can be computed.

```python
"""Leverage Dashboard widget for `status --dashboard`."""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

HISTORY_PATH = Path("dashboard/history.jsonl")
AUTOMATE_OCCURRENCES = 10
AUTOMATE_MAX_MEDIAN_S = 2.0
TOP_N_SIGNATURES = 10
WEEK = timedelta(days=7)


@dataclass
class Panel:
    title: str
    rows: list[list[str]]
    actions: dict[str, str] = field(default_factory=dict)


@dataclass
class Snapshot:
    ts: str
    kb_entries: int
    kb_entries_per_day: float
    cumulative_entries: int
    top_signatures: list[dict]
    automation_candidates: list[str]
    cost_per_task: float
    tasks_total: int
    tasks_median_duration: float


# ---------------------------------------------------------------- collection

def load_entries(store) -> list[dict]:
    return list(store.all())


def kb_growth_curve(entries: Sequence[dict], days: int = 30) -> tuple[list[int], list[int]]:
    """Return (per-day new entry counts, cumulative counts) for the last `days` days."""
    today = datetime.now(timezone.utc).date()
    per_day = [0] * days
    for e in entries:
        d = e["created_at"].date()
        idx = (today - d).days
        if 0 <= idx < days:
            per_day[days - 1 - idx] += 1
    cumulative, running = [], 0
    for c in per_day:
        running += c
        cumulative.append(running)
    return per_day, cumulative


def task_signatures(entries: Sequence[dict]) -> dict[str, list[float]]:
    sigs: dict[str, list[float]] = defaultdict(list)
    for e in entries:
        if e.get("kind") != "task":
            continue
        sigs[e["signature"]].append(float(e["duration_s"]))
    return sigs


def top_signatures(sigs: dict[str, list[float]], n: int = TOP_N_SIGNATURES) -> list[dict]:
    ranked = sorted(sigs.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:n]
    return [
        {"signature": s, "count": len(d), "median_duration_s": round(statistics.median(d), 3)}
        for s, d in ranked
    ]


def automation_candidates(sigs: dict[str, list[float]]) -> list[str]:
    return sorted(
        s for s, d in sigs.items()
        if len(d) >= AUTOMATE_OCCURRENCES and statistics.median(d) < AUTOMATE_MAX_MEDIAN_S
    )


def cost_per_task(entries: Sequence[dict]) -> float:
    tasks = [e for e in entries if e.get("kind") == "task"]
    if not tasks:
        return 0.0
    return round(sum(float(e.get("cost", 0.0)) for e in tasks) / len(tasks), 5)


# ---------------------------------------------------------------- history

def append_snapshot(snap: Snapshot, path: Path = HISTORY_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(snap), sort_keys=True) + "\n")


def load_history(path: Path = HISTORY_PATH) -> list[Snapshot]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(Snapshot(**json.loads(line)))
    return out


def week_over_week(history: Sequence[Snapshot]) -> dict[str, float]:
    """Delta of the most recent snapshot vs. the snapshot ~7 days older."""
    if not history:
        return {}
    latest = max(history, key=lambda s: s.ts)
    cutoff = datetime.fromisoformat(latest.ts) - WEEK
    prior = [s for s in history if datetime.fromisoformat(s.ts) <= cutoff]
    if not prior:
        return {}
    base = max(prior, key=lambda s: s.ts)
    return {
        "kb_entries": latest.kb_entries - base.kb_entries,
        "entries_per_day": round(latest.kb_entries_per_day - base.kb_entries_per_day, 3),
        "cost_per_task": round(latest.cost_per_task - base.cost_per_task, 5),
        "tasks_total": latest.tasks_total - base.tasks_total,
    }


# ---------------------------------------------------------------- rendering

def _table(rows: Sequence[Sequence[str]]) -> str:
    if not rows:
        return "  (no data)"
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    out = ["  " + "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(rows[0]))]
    out.append("  " + "  ".join("-" * w for w in widths))
    out += ["  " + "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(r[1:])) for r in rows[1:]]
    return "\n".join(out)


def render_dashboard(store, path: Path = HISTORY_PATH) -> str:
    entries = load_entries(store)
    per_day, cumulative = kb_growth_curve(entries)
    sigs = task_signatures(entries)
    tops = top_signatures(sigs)
    cands = automation_candidates(sigs)
    cpt = cost_per_task(entries)

    snap = Snapshot(
        ts=datetime.now(timezone.utc).isoformat(),
        kb_entries=len(entries),
        kb_entries_per_day=round(per_day[-1], 3),
        cumulative_entries=cumulative[-1] if cumulative else 0,
        top_signatures=tops,
        automation_candidates=cands,
        cost_per_task=cpt,
        tasks_total=sum(len(v) for v in sigs.values()),
        tasks_median_duration=round(
            statistics.median([d for v in sigs.values() for d in v]), 3
        ) if sigs else 0.0,
    )
    append_snapshot(snap, path)
    deltas = week_over_week(load_history(path))

    actions = {s: f"automate {s}" for s in cands}
    blocks = [
        "Leverage Dashboard",
        "=" * 60,
        f"[1] KB growth curve (last {len(per_day)} days)",
        _table([["day", "new", "cumulative"]] +
               [[str(i + 1), str(per_day[i]), str(cumulative[i])] for i in range(len(per_day))]),
        "",
        f"[2] Top {TOP_N_SIGNATURES} recurring task signatures",
        _table([["signature", "count", "median_s"]] +
               [[t["signature"], str(t["count"]), str(t["median_duration_s"])] for t in tops]),
        "",
        f"[3] Automation candidates (>= {AUTOMATE_OCCURRENCES} runs, "
        f"< {AUTOMATE_MAX_MEDIAN_S}s median)",
        _table([["signature", "run", "action"]] +
               [[s, str(len(sigs[s])), actions[s]] for s in cands]),
        "",
        "[4] Cost-per-task trend",
        _table([["metric", "now", "wow"]] +
               [["cost_per_task", str(cpt), str(deltas.get("cost_per_task", "n/a"))],
                ["kb_entries", str(snap.kb_entries), str(deltas.get("kb_entries", "n/a"))],
                ["entries_per_day", str(snap.kb_entries_per_day),
                 str(deltas.get("entries_per_day", "n/a"))]]),
        "",
        f"history: {path} ({len(load_history(path))} snapshots