The current file content is empty, so I'll create the widget from scratch. Since no language or framework was specified, I'll build it as a self-contained Python module (matching the `--json` export hint) with the four panels, the JSON exporter, and the stagnation alert.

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

Usage:
    learning_flywheel.py --input events.jsonl
    learning_flywheel.py --input events.jsonl --json > flywheel.json
    learning_flywheel.py --input events.jsonl --dashboard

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
from typing import Dict, Iterable, List, Optional, Tuple

SPARK_BLOCKS = "▁▂▃▄▅▆▇█"
GAUGE_WIDTH = 40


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


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def _parse_ts(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_events(path: str) -> Tuple[List[