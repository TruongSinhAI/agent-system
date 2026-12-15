"""Terminal health dashboard for the task-automation CLI.

Adds a ``dashboard`` subcommand that renders a four-panel health widget:

1. **Throughput** -- sparkline of tasks per hour over the trailing 24 hours
   (``--window-hours`` to widen it) plus peak hour and hourly average.
2. **Success rate** -- observed success rate with the ``suspect_success``
   overlay loaded from ``observability.yaml``; any task type whose rate sits
   above its configured ceiling is tagged ``SUSPECT``.
3. **Knowledge base** -- growth curve (cumulative entries) plus the top-5
   most-retrieved entries.
4. **Compounding index** -- ``(entries with count >= 2) / total entries``,
   i.e. how much of the KB is validated pattern rather than one-off.

Two operational modes are supported:

``dashboard --json``
    Emit a stable, machine-readable payload on stdout for cron piping
    (Prometheus text scrapers, ``jq``, log shippers).

``dashboard --watch 5``
    Refresh in place every 5 seconds using :class:`rich.live.Live` (falls back
    to a full-screen clear when ``rich`` is unavailable). With ``--json`` it
    emits one JSON object per line (JSON Lines).

The command is intentionally free of hard dependencies on the data layer: pass
any object implementing :class:`StatsProvider` (see :meth:`StatsProvider.snapshot`)
or let the built-in deterministic sample provider be used for demos/tests.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

SCHEMA_VERSION = "1.0"
COMMAND_NAME = "dashboard"
DEFAULT_WINDOW_HOURS = 24
DEFAULT_TOP_N = 5
DEFAULT_WATCH_SECONDS = 5
DEFAULT_OBSERVABILITY_PATH = os.path.join("config", "observability.yaml")
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"
COMPOUNDING_MIN_COUNT = 2
SUSPECT_SUCCESS_KEY = "suspect_success"
SUSPECT_MARKER = "SUSPECT"

try:  #