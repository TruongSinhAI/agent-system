```python
#!/usr/bin/env python3
"""
kb_trend_dashboard.py
=====================

Dashboard widget that renders a 14-day trend across three stacked panels:

  (a) Daily task volume + success-rate / quality-score overlay
  (b) Median duration and median token cost per task_type, with a
      delta-vs-7-days-ago indicator
  (c) "KB coverage" gauge: % of today's tasks that matched an existing KB
      entry vs. ran cold, plus a table of the top 5 un-covered
      high-frequency task types ranked by cumulative token cost

Also provides:

  * ``--export csv``  -> writes one CSV per panel plus an alerts CSV
  * an alert rule that fires when any task_type's median token cost rises
    more than 25% week-over-week (i.e. last 7 days vs. the 7 days before)

Usage
-----
    python kb_trend_dashboard.py tasks.jsonl --as-of 2024-06-15
    python kb_trend_dashboard.py tasks.jsonl --export csv --out-dir reports/
    python kb_trend_dashboard.py tasks.jsonl --cost-delta 0.25 --strict

Input format: JSON Lines, one task per line. Recognised keys (aliases in
brackets)::

    {"ts": "2024-06-15T09:12:44Z",        # [timestamp, time, created_at]
     "task_type": "sql_generation",       # [type, kind]
     "status": "success",                 # [state, result]
     "quality_score": 0.87,               # [quality, score]
     "duration_ms": 4210,                 # [duration, latency_ms]
     "token_cost": 1830,                  # [tokens, cost]
     "kb_entry_id": "KB-2291"}            # [kb_id, kb_entry]  (null = ran cold)
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from