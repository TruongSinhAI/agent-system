```python
#!/usr/bin/env python3
"""
Efficiency & Reliability dashboard for the agent runtime.

This module adds a single dashboard widget ("Efficiency & Reliability") that
renders four time-series panels over a selectable 7 / 30 / 90-day window:

  (a) p50 / p95 task latency per task class,
  (b) token cost per successful task with a cost-per-outcome trend line,
  (c) a tool-call frequency histogram with the top-5 tools highlighted, and
  (d) a knowledge-base growth curve overlaid with the recall hit-rate.

A fifth panel, "stale knowledge", lists every knowledge-base entry whose
``seen_count`` has been unchanged for 14 or more days, i.e. entries that are
still being recalled but have not been reinforced by a fresh observation.

All panels are wired to the ``task_metrics``, ``tool_calls``,
``knowledge_entries`` and ``recall_events`` tables, which are populated by the
verification rule update (see ``register_verification_rule`` / ``record_task``).
The dashboard is reachable from the existing CLI via the new ``--dashboard``
flag, which serves it locally.

Usage
-----
    agent --dashboard                      # serve http://127.0.0.1:8765
    agent --dashboard --port 9000 --no-browser
    agent --dashboard --window 30          # 7 | 30 | 90 day window
    agent --dashboard-once                 # terminal snapshot, no server

The metrics tables are created on first use; no migration step is required.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import math
import os
import socketserver
import sqlite3
import threading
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
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

WINDOW_CHOICES: Tuple[int, ...] = (7, 30, 90)

STALE_KNOWLEDGE_DAYS = 14
TOP_TOOLS_HIGHLIGHTED = 5
TOP_SIGNATURES = 10

LATENCY_PERCENTILES: Tuple[float, float] = (50.0, 95.0)


# --------------------------------------------------------------------------- #
# Small numeric helpers
# --------------------------------------------------------------------------- #

def _percentile(values