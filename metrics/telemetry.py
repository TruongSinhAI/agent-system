"""Task telemetry: 4-dimensional task scorecards, daily rollups, and dashboard.

Replaces the old binary success/fail counter with a per-task scorecard that
records four dimensions at once:

    success (bool), latency_ms, token_cost, retry_count, human_correction_count

Every recorded task is appended to the raw event log and folded into a daily
rollup table in `metrics/timeseries.db` (SQLite) so trends are queryable
without replaying raw logs.

`metrics dashboard` renders a 7-day sparkline grid — one row per dimension —
plus a *silent degradation* alert that fires when p95 latency rises by more
than 25% or average retries rise by more than 0.5 while the success rate is
still pinned at 100%.

On top of the scorecard, a trace layer records one JSON object per task in
`metrics/traces.jsonl` carrying the richer per-call detail:

    task_id, timestamp, task_type, duration_ms, token_in, token_out,
    tool_calls, retry_count, cache_hit, kb_hits

Tracing is wired into the task executor through a single `@traced` decorator,
so call sites need no manual instrumentation, and `kb query` pushes the KB ids
it returned into the active trace automatically.

Per-task telemetry beyond pass/fail is appended to `metrics/runs.jsonl`:

    task_id, timestamp, task_type, signature, duration_ms, token_in,
    token_out, tool_call_count, retry_count, cache_hit, success

`metrics report --window 7d` reads that run log and prints p50/p95/p99
latency, cost per task, the top-5 slowest task signatures, and a
day-over-day delta table. Any signature whose p95 latency rises by more than
25% against its trailing 7-day baseline is flagged as a `regression`.

Only the standard library is used.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import threading
import time
import functools
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [