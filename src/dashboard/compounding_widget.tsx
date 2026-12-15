"""Compounding Index: dashboard widget, route, and weekly digest email.

Assumed schema (Postgres):
  knowledge_entries(id, title, created_at)
  retrieval_events(id, entry_id, task_id, retrieved_at)
  task_outputs(task_id, entry_id)
  tasks(id, task_type, steps, created_at)
"""
from __future__ import annotations

import datetime as dt
import html
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Callable, Sequence

from flask import Blueprint, current_app, render_template

SPARK_BARS = "▁▂▃▄▅▆▇█"
WEEKS = 8
DEAD_KNOWLEDGE_DAYS = 30
QUERY = Callable[[str, dict], list[dict]]

_WEEKS_CTE = """
WITH weeks AS (
  SELECT generate_series(
           date_trunc('week', %(today)s::timestamptz - (%(weeks)s - 1) * INTERVAL '1 week',
           date_trunc('week', %(today)s::timestamptz),
           INTERVAL '1 week') AS week_start
)
"""

_ADDED_SQL = _WEEKS_CTE + """
SELECT w.week_start, COUNT(k.id) AS value
FROM weeks w
LEFT JOIN knowledge_entries k ON date_trunc('week', k.created_at) = w.week_start
GROUP BY w.week_start ORDER BY w.week_start
"""

_RETRIEVED_SQL = _WEEKS_CTE + """
SELECT w.week_start, COUNT(r.id) AS value
FROM weeks w
LEFT JOIN retrieval_events r ON date_trunc('week', r.retrieved_at) = w.week_start
GROUP BY w.week_start ORDER BY w.week_start
"""

_HIT_RATE_SQL = _WEEKS_CTE + """
SELECT w.week_start,
       CASE WHEN COUNT(r.id) = 0 THEN NULL
            ELSE COUNT(o.entry_id)::numeric / COUNT(r.id) END AS value
FROM weeks w
LEFT JOIN retrieval_events r ON date_trunc('week', r.retrieved_at) = w.week_start
LEFT JOIN task_outputs o ON o.task_id = r.task_id AND o.entry_id = r.entry_id
GROUP BY w.week_start ORDER BY w.week_start
"""

_STEPS_BY_TYPE_SQL = _WEEK