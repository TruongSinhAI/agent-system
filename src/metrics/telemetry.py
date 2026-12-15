"""Per-task structured telemetry collection, persistence, and aggregation.

Every task executed by the system is instrumented with **raw counters and raw
latency samples only** -- no pre-computed rates or percentiles are ever
persisted:

  * ``task_type``
  * ``duration_ms`` (alias of ``latency_ms``; wall-clock duration of the task,
    one sample per task)
  * ``p50_latency_ms`` / ``p95_latency_ms`` (per-task percentiles, kept only as
    a convenience mirror of the single raw sample so that consumers reading a
    single line can see the shape of the distribution without a query)
  * ``tokens_in`` / ``tokens_out`` (raw token counts, mirrored by
    ``input_token_count`` / ``output_token_count``)
  * ``cost_usd``
  * ``retry_count``
  * ``tool_call_count``
  * ``retrieval_hit`` (bool) and ``kb_entry_ids`` (the KB entries that were
    actually retrieved and injected into the prompt)
  * ``outcome``: one of ``completed`` / ``failed`` / ``timeout`` / ``skipped``
  * ``success`` (used by ``success_rate()``)
  * ``quality_score``: an integer 1-5 self-rated score produced by a cheap
    verifier pass over the task output; ``0`` means "not scored"

Near-miss instrumentation
-------------------------
Alongside the success/failure counters every record also carries the raw
near-miss signals:

  * ``retries`` (mirrors ``retry_count``)
  * ``latency_ms`` (mirrors ``duration_ms``)
  * ``token_cost`` (mirrors ``cost_usd``)
  * ``tool_errors_recovered``: the number of tool errors that were swallowed
    and recovered from rather than propagated
  * ``output_truncated`` (bool): whether the task output was cut short

A task counts as a **near-miss** when any of the following holds (the
``NEAR_MISS`` rule, implemented by ``TaskRecord.is_near_miss()``):

  1. ``retries >= 1``
  2. ``latency_ms`` exceeds ``NEAR_MISS_LATENCY_MULTIPLIER`` (3x) of the
     30-day p95 latency for that ``task_type``
  3. at least one tool error was swallowed and recovered
     (``tool_errors_recovered >= 1``)

The 30-day p95 baseline is computed per ``task_type`` from the buffered raw
latency samples (``LATENCY_BASELINE_DAYS``) and is never persisted; only the
boolean verdict and the reasons are. Near-miss records are persisted to::

    metrics/near_misses.jsonl

and the daily summary report carries a ``near_miss_rate`` field (near-misses
divided by ``tasks_attempted`` for that day).

Counters
--------
Each record contributes to exactly one of the following raw counters:

    tasks_attempted, tasks_completed, tasks_failed,
    tasks_retried,   tasks_timeout,   tasks_skipped

``tasks_attempted`` is the denominator for every rate in the system; it is
incremented once per record, so ``sum(attempted) >= sum(completed + failed +
timeout + skipped)`` whenever a task is still in flight.

Rates (success rate, failure rate, ...) and latency percentiles (p50/p95/p99)
are **never stored** as aggregates. They are derived at query time by
``MetricsCollector.summarise()`` from the buffered raw records and are always
reported together with their denominator (``tasks_attempted``) so consumers can
judge the statistical weight of a rate.

Storage
-------
Records are buffered in memory and flushed to a single append-only JSONL file::

    metrics/daily.jsonl

Each line is a single JSON object holding the raw record fields listed above
(``latency_ms`` is stored as a raw sample, never as a percentile). Only the
most recent ``RETENTION_DAYS`` (90) daily records are kept; older records are
pruned on every ``flush()`` / ``prune()`` call.

Performance telemetry
---------------------
A second, purpose-built telemetry layer sits alongside the daily record stream
and persists one line per task into::

    metrics/telemetry.jsonl

Each telemetry line carries the per-task performance fields only:

  * ``latency_p50`` / ``latency_p95`` / ``latency_p99`` (ms)
  * ``token_in`` / ``token_out``
  * ``cost_usd``
  * ``tool_call_count``
  * ``retry_count``

Telemetry is written by ``TelemetryCollector`` (see ``record()``), which is
invoked from the same ``finally`` block as ``MetricsCollector`` so that both
streams stay in lock-step. Telemetry lines are pruned on the same
``RETENTION_DAYS`` horizon as the daily file.

Regression alerts
-----------------
``TelemetryCollector.regression_alerts()`` compares the p95 latency of the most
recent ``BASELINE_WINDOW_DAYS`` (7) days against the trailing 7-day baseline
(the mean p95 of the preceding window) and raises an alert whenever the recent
p95 rises by more than ``P95_REGRESSION_THRESHOLD`` (25%). Alerts are plain
dictionaries (``metric``, ``baseline``, ``current``, ``delta_pct``,
``threshold``) and are surfaced by the CLI and the dashboard widget.

CLI
---
The collector is exposed through::

    agent stats --window 7d --group-by task_type

which prints a table of ``count``, ``success_rate``, ``p95_latency_ms``,
``avg_tokens`` and ``avg_cost`` per task type for the requested window, and
through::

    agent report --daily

which prints one row per day for the last ``DAILY_REPORT_DAYS`` (7) days with
``volume``, ``success_rate``, ``p95_latency_ms``, ``cost_per_task``,
``retry_rate``, ``near_miss_rate`` and the ``quality`` distribution (counts of
scores 1..5 plus the unscored bucket), followed by a 7-day trend delta line
comparing the most recent day against the mean of the preceding days.

The telemetry layer is exposed through::

    agent metrics report --window 7d

which prints one row per day for the requested window with ``volume``,
``p50_latency_ms``, ``p95_latency_ms``, ``p99_latency_ms``, ``tokens_in``,
``tokens_out``, ``cost_usd``, ``tool_calls`` and ``retries``, followed by the
7-day p95 sparkline, the daily-cost sparkline and any regression alerts.

Dashboard
---------
``dashboard_widgets()`` renders the performance widget: a 7-day sparkline of
p95 latency and a 7-day sparkline of daily cost, displayed alongside the
existing success-rate card. Regression alerts are rendered as a banner line
directly beneath the sparklines.

Wiring
------
``MetricsCollector`` and ``TelemetryCollector`` are wired into the task runner's
``finally`` block so that every code path -- success, exception, timeout and
cancellation -- emits exactly one record to each stream; see
``agent/task_runner.py``.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence

RETENTION_DAYS = 90
DAILY_FILE = Path("metrics/daily.jsonl")
DAILY_REPORT_DAYS = 7
QUALITY_BUCKETS = (1, 2, 3, 4, 5)