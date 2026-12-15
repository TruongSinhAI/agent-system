```python
#!/usr/bin/env python3
"""
ops dashboard -- four-panel operational dashboard.

Panels
  1. throughput sparkline      tasks per hour over the last 7 days
  2. clean_success_rate gauge  current rate with the 7d baseline overlaid
  3. latency histogram         p50 / p95 per task_type
  4. knowledge base growth     entry count (bars) + kb_hit rate (line)

Usage
  dashboard --port 8765              serve a single self-contained HTML page
  dashboard --snapshot out.png       render the same four panels to a PNG
  dashboard --port 8765 --snapshot out.png

No external JS/CSS dependencies: the served page is one HTML document with
inline CSS, inline SVG and inline vanilla JS.  No external Python packages:
the PNG writer is a pure-stdlib encoder.
"""

import argparse
import json
import math
import os
import struct
import sys
import time
import zlib
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WINDOW_HOURS = 7 * 24
DATA_PATH = os.environ.get("OPS_DASHBOARD_DATA", "tasks.jsonl")
KB_PATH = os.environ.get("OPS_DASHBOARD_KB", "kb_index.json")
LAT_BINS = [0, 25, 50, 100, 250, 500, 1000, 2500, 10000]

# ---------------------------------------------------------------- data layer


def _ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    return time.mktime(time.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S"))


def load_events(path=DATA_PATH):
    events = []
    if not os.path.exists(path):
        return events
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            events.append(
                {
                    "ts": _ts(e.get("ts", e.get("time", 0))),
                    "task_type":