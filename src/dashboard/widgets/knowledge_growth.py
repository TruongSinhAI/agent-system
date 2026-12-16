```python
#!/usr/bin/env python3
"""Learning Flywheel dashboard widget.

Renders four panels from a task-event log:
  1. KB growth sparkline (entries/day, last 30d)
  2. Playbook coverage gauge (% of today's tasks hitting an existing playbook)
  3. Top-10 repeated task signatures (hit counts, median duration saved per hit)
  4. Estimated cumulative time/token saved

Also supports `--json` export and emits a stagnation alert when 7-day
coverage is flat while task volume grows (KB not keeping up with workload).

Dashboard widgets
-----------------
The `knowledge_growth` widget renders a 30-day dual-axis chart (bars = daily
task volume, line = cumulative knowledge base entries) alongside a side panel
with two tables:

  * "Unlearned task types"  -- task types with >10 occurrences and zero
    knowledge entries attributed to them.
  * "Top reused approaches" -- the most frequently replayed signatures with
    their hit counts and median time saved.

Widgets are registered in `DASHBOARD_REGISTRY` and can be composed with
`--dashboard knowledge_growth,coverage`.

Usage:
    learning_flywheel.py --input events.jsonl
    learning_flywheel.py --input events.jsonl --json > flywheel.json
    learning_flywheel.py --input events.jsonl --dashboard
    learning_flywheel.py --input events.jsonl --dashboard knowledge_growth

Input is JSONL. Each line is one of:
    {"type": "kb_entry", "ts": "2024-05-01T10:00:00Z"}
    {"type": "task", "ts": "...", "signature": "deploy:rollback",
     "playbook_hit": true, "duration_s": 42.0, "tokens": 1800,
     "baseline_duration_s": 300.0, "baseline_tokens": 9000}   # baselines optional
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple

SPARK_BLOCKS = "▁▂▃▄▅▆▇█"
GAUGE_WIDTH = 40

WINDOW_DAYS = 30
UNLEARNED_THRESHOLD = 10
TOP_APPROACHES = 10


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #

@dataclass
class TaskEvent:
    ts: datetime
    signature: str
    playbook_hit: bool
    duration_s: float
    tokens: int
    baseline_duration_s: Optional[float] = None
    baseline_tokens: Optional[int] = None
    plan_steps: Optional[int] = None
    baseline_plan_steps: Optional[int] = None
    cited_entry: Optional[str] = None

    @property
    def task_type(self) -> str:
        """Coarse grouping key: the namespace part of the signature."""
        return self.signature.split(":", 1)[0] if ":" in self.signature else self.signature


@dataclass
class DailyBucket:
    day: date
    task_count: int = 0
    kb_entries: int = 0
    hits: int = 0
    citations: int = 0
    step_deltas: List[int] = field(default_factory=list)
    cumulative_kb: int = 0


@dataclass
class Tiles:
    kb_entry_count: int
    kb_hit_rate: float          # share of tasks whose cited entry was used in the plan
    avg_step_reduction: float   # average plan-step reduction when a hit occurs


@dataclass
class ApproachRow:
    signature: str
    hits: int
    median_saved_s: float
    median_saved_tokens: float


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def _parse_ts(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_events(path: str) -> Tuple[List[TaskEvent], List[datetime]]:
    """Return (task events, kb entry timestamps) from a JSONL log."""
    tasks: List[TaskEvent] = []
    kb: List[datetime] = []

    with open(path, "r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warning: line {lineno}: {exc}", file=sys.stderr)
                continue

            kind = rec.get("type")
            ts_raw = rec.get("ts")
            if not ts_raw:
                print(f"warning: line {lineno}: missing 'ts'", file=sys.stderr)
                continue
            ts = _parse_ts(ts_raw)

            if kind == "kb_entry":
                kb.append(ts)
            elif kind == "task":
                tasks.append(
                    TaskEvent(
                        ts=ts,
                        signature=rec.get("signature", "<unknown>"),
                        playbook_hit=bool(rec.get("playbook_hit", False)),
                        duration_s=float(rec.get("duration_s", 0.0) or 0.0),
                        tokens=int(rec.get("tokens", 0) or 0),
                        baseline_duration_s=rec.get("baseline_duration_s"),
                        baseline_tokens=rec.get("baseline_tokens"),
                        plan_steps=rec.get("plan_steps"),
                        baseline_plan_steps=rec.get("baseline_plan_steps"),
                        cited_entry=rec.get("c