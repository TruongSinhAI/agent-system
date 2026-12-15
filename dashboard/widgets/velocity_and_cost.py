#!/usr/bin/env python3
"""
Volume, Latency & Cost dashboard.

Serves a single-page dashboard backed by JSONL telemetry files.

Three time-series (switchable over 7 / 30 / 90 days):
  1. tasks completed per day
  2. p50 / p95 task latency per day
  3. token + API cost per task, broken down by task type

Plus a table of the top 10 highest-cost task types, each with a one-click
"add to golden suite" action.

Entrypoint:
    dashboard serve --port 8080

Expected telemetry record (telemetry/*.jsonl), one JSON object per line,
missing keys are tolerated:

    {"ts": "2024-05-01T12:00:00Z", "task_type": "summarize",
     "status": "ok", "latency_ms": 812,
     "tokens": 1500, "api_cost": 0.004, "cost": 0.007}

`tokens` may be an int or {"input": n, "output": m}.
`cost` may be an int/float or {"tokens": x, "api": y}.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DEFAULT_PORT = 8080
DEFAULT_DIR = "telemetry"
GOLDEN_SUITE_FILE = "golden_suite.json"
DEFAULT_TOKEN_RATE = 2e-6  # USD per token (token cost + api cost combined)
MAX_SERIES_TYPES = 5      # how many task types to plot in the cost chart

_lock = threading.Lock()

# --------------------------------------------------------------------------
# telemetry loading
# --------------------------------------------------------------------------


def _parse_ts(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def _token_count(value):
    if value is None:
        return 0
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, dict):
        total = 0
        for key in ("input", "output", "total", "prompt", "completion", "tokens"):
            sub = value.get(key)
            if isinstance(sub, (int, float)) and not isinstance(sub, bool):
                total += int(sub)
        return total
    return 0


def _cost_parts(value):
    """Return (token_cost, api_cost) in USD for a record."""
    token_cost = 0.0
    api_cost = 0.0

    raw_tokens = value.get("tokens")
    if isinstance(raw_tokens, dict) and "cost" in raw_tokens:
        token_cost += float(raw_tokens.get("cost") or 0.0)
    else:
        token_cost += _token_count(raw_tokens) * DEFAULT_TOKEN_RATE

    if "token_cost" in value:
        token_cost += float(value.get("token_cost") or 0.0)
    if "api_cost" in value:
        api_cost += float(value.get("api_cost") or 0.0)
    if "cost" in value and isinstance(value["cost"], dict):
        cost = value["cost"]
        if "tokens" in cost:
            token_cost += float(cost.get("tokens") or 0.0)
        if "api" in cost:
            api_cost += float(cost.get("api") or 0.0)
    elif "cost" in value and isinstance(value["cost"], (int, float)):
        # legacy flat cost: treat as api cost unless tokens were free-form
        api_cost += float(value["cost"])

    return token_cost, api_cost


def load_records(directory):
    """Read every *.jsonl file in `directory` and normalise the records."""
    records = []
    if not os.path.isdir(directory):
        return records

    for name in sorted(os.listdir(directory)):
        if not name.endswith(".jsonl"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        raw = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    ts = _parse_ts(raw.get("ts") or raw.get("timestamp") or raw.get("time"))
                    if ts is None:
                        continue
                    token_cost, api_cost = _cost_parts(raw)
                    latency = raw