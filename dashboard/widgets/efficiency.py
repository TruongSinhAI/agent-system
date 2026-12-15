```python
#!/usr/bin/env python3
"""
Efficiency & Reliability dashboard for the agent runtime.

This module adds a single dashboard widget ("Efficiency & Reliability") that
renders, over a rolling 7-day window:

  (a) p50 / p95 / p99 task latency as a 7-day sparkline,
  (b) tokens + estimated cost per task with a 7-day trend,
  (c) a knowledge-reuse gauge: % of tasks served by a cached plan vs. a full
      re-planning pass, and
  (d) a top-10 "repeat task signatures" table identifying candidates for a
      dedicated automation.

All four panels are wired to the `task_metrics` table, which is populated by
the verification rule update (see `register_verification_rule` /
`record_task`).  The dashboard is reachable from the existing CLI via the new
`--dashboard` flag, which serves it locally.

Usage
-----
    agent --dashboard                      # serve http://127.0.0.1:8765
    agent --dashboard --port 9000 --no-browser
    agent --dashboard --dashboard-days 30
    agent --dashboard-once                 # terminal snapshot, no server

The metrics table is created on first use; no migration step is required.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import socketserver
import sqlite3
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "MetricsStore",
    "record_task",
    "register_verification_rule",
    "build_dashboard_payload",
    "render_terminal_snapshot",
    "render_dashboard_html",
    "serve_dashboard",
    "add_dashboard_arguments",
]


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_DB_PATH = os.environ.get(
    "AGENT_METRICS_DB",
    os.path.join(os.path.expanduser("~"), ".agent", "metrics.db"),
)

DEFAULT_WINDOW_DAYS = 7
DEFAULT_HOST =