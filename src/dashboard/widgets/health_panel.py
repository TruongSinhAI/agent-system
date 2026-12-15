```python
#!/usr/bin/env python3
"""
health_panel.py — HealthPanel dashboard widget for the agent/KB system.

Four tiles:
  1. Success Rate      — raw vs verified, with a 7-day sparkline
  2. Throughput        — tasks/day with 7d and 30d moving averages
  3. Knowledge Growth  — entry count, new this week, retrieval hit-rate
  4. Attention Queue   — top 5 items needing human review, ranked by
                         (unverified tasks + low-confidence KB entries
                          + p95 duration outliers)

Usage:
    system dashboard --port 8080     # serve HTML dashboard on :8080
    system dashboard --once          # print plain-text snapshot (cron/CI)

The module is self-contained: it degrades gracefully to a synthetic
in-memory data source when no backing store is configured, so it can be
wired up before the persistence layer lands.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

SPARK_BLOCKS = "▁▂▃▄▅▆▇█"

SUCCESS_WINDOW_DAYS = 7
THROUGHPUT_SHORT_MA = 7
THROUGHPUT_LONG_MA = 30
KB_WEEK_DAYS = 7

ATTENTION_TOP_N = 5

# Attention queue weights (tunable via env or CLI).
W_UNVERIFIED = float(os.environ.get("HP_W_UNVERIFIED", "3.0"))
W_LOW_CONFIDENCE = float(os.environ.get("HP_W_LOWCONF", "2.0"))
W_DURATION_OUTLIER = float(os.environ.get("HP_W_OUTLIER", "1.5"))

LOW_CONFIDENCE_THRESHOLD = float(os.environ.get("HP_LOWCONF", "0.60"))
DURATION_OUTLIER_PCT = float(os.environ.get("HP_OUTLIER_PCT", "95"))

# --------------------------------------------------------------------------
