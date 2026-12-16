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

Knowledge Growth widget
-----------------------
`--dashboard knowledge_growth` (alias: `kb_growth`) renders a compact
knowledge-base health card:

  * total entries currently in the KB
  * 7-day and 30-day delta (entries captured in the window)
  * top 5 tags by capture count
  * top 5 most-retrieved entries
  * stale entries count (no retrieval for STALE_DAYS days)

Knowledge Compounding widget
----------------------------
`--dashboard knowledge_compounding` (alias: `compounding`) renders a four
panel card that shows whether the KB is actually compounding:

  1. "KB entries / 30d"   -- sparkline of daily knowledge_base_entries with
     the day-over-day delta printed next to each bar.
  2. "Coverage matrix"    -- task_type x entry_count grid; task types with
     high volume (>= COMPOUNDING_HOT_VOLUME tasks) and zero attributed
     entries are flagged with "!!" and listed as gaps.
  3. "Reuse rate"         -- tasks_that_used_kb_entry / total_tasks, rendered
     as a percentage trend (7-day buckets, last 30 days).
  4. "Golden recipes"     -- top 5 signatures by seen_count with the average
     tokens saved relative to the first-use baseline for that signature.

Registration
------------
The widget is registered in `DASHBOARD_REGISTRY` and in
`dashboard/config.yaml` under the `compounding` section:

    compounding:
      widget: knowledge_compounding
      alias: compounding
      window_days: 30
      hot_volume: 10
      golden_recipes: 5
      panels:
        - kb_entries_sparkline
        - coverage_matrix
        - reuse_rate_trend
        - golden_recipes

Companion job
-------------
`src/jobs/weekly_digest.py` posts/emails a weekly summary built from the same
log: new entries, promoted entries, pruned entries and the unverified-task
ratio reported by the verifier.

Usage:
    learning_flywheel.py --input events.jsonl
    learning_flywheel.py --input events.jsonl --json > flywheel.json
    learning_flywheel.py --input events.jsonl --dashboard
    learning_flywheel.py --input events.jsonl --dashboard knowledge_growth
    learning_flywheel.py --input events.jsonl --dashboard compounding

Input is JSONL. Each line is one of:
    {"type": "kb_entry", "ts": "2024-05-01T10:00:00Z", "id": "kb-1",
     "tags": ["deploy"], "retrievals": 12, "last_retrieved": "...",
     "promoted": false, "pruned": false, "verified": true}
    {"type": "task", "ts": "...", "signature": "deploy:rollback",
     "playbook_hit": true, "duration_s": 42.0, "tokens": 1800,
     "baseline_duration_s": 300.0, "baseline_tokens": 9000}   # baselines optional
    {"type": "verify", "ts": "...", "signature": "...", "status": "unverified"}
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

COMPOUNDING_WINDOW_DAYS = 30
COMPOUNDING_HOT_VOLUME = 10
COMPOUNDING_GOLDEN_RECIPES = 5
COMPOUNDING_TREND_BUCKETS = 7


def _parse_ts