"""Terminal health dashboard for the task-automation CLI.

Adds a ``dashboard`` subcommand that renders a four-widget health panel:

1. **Throughput** -- sparkline of tasks/day over the trailing window (14 days
   by default) plus totals, averages and week-over-week delta.
2. **Quality** -- score trend sparkline measured against the configured
   baseline, with delta and warn/fail thresholds.
3. **Task types** -- top 5 task types by volume with p50/p95 latency and a
   week-over-week trend arrow.
4. **Knowledge base** -- entry growth (sparkline + weekly delta) and the
   retrieval hit-rate gauge.

Two operational modes are supported:

``dashboard --watch 60``
    Refresh in place every 60 seconds using :class:`rich.live.Live` (falls back
    to a full-screen clear when ``rich`` is unavailable).

``dashboard --json``
    Emit a stable, machine-readable payload on stdout for piping into
    monitoring systems (Prometheus text scrapers, ``jq``, log shippers).
    Combined with ``--watch`` it emits one JSON object per line (JSON Lines).

The command is intentionally free of hard dependencies on the data layer: pass
any object implementing :class:`StatsProvider` (see :meth:`StatsProvider.snapshot`)
or let the built-in deterministic sample provider be used for demos/tests.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

SCHEMA_VERSION = "1.0"
COMMAND_NAME = "dashboard"
DEFAULT_WINDOW_DAYS = 14
DEFAULT_TOP_N = 5
DEFAULT_WATCH_SECONDS = 60
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"

QUALITY_WARN_DELTA = -2.0
QUALITY_FAIL_DELTA = -5.0
HIT_RATE_WARN = 0.75
HIT_RATE_FAIL = 0.60

try:  # pragma: no cover - optional dependency
    from rich import box
    from rich