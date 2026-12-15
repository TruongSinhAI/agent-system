"""Structured per-task telemetry for the `system` CLI.

The collector replaces the legacy binary success/failure counter with a
record-per-task telemetry stream that keeps the *shape* of a run, not just its
verdict:

    {
      "task_id":          str,
      "timestamp":        str,   # ISO-8601, UTC
      "duration_ms":      int,
      "tokens_in":        int,
      "tokens_out":       int,
      "cost_usd":         float,
      "tool_calls":       [str, ...],
      "tool_call_count":  int,
      "retry_count":      int,
      "validation_score": float, # 0.0 - 10.0
      "verifier_name":    str,
      "error_class":      str,
      "silent_failure":   bool,  # "success" with empty/invalid output
      "silent_failure_reason": str
    }

Records are persisted two ways:

* ``data/metrics/tasks.parquet`` -- one flat row per task, written through
  ``pandas``/``pyarrow`` when available (a ``tasks.jsonl`` sidecar is always
  kept so nothing is lost when the parquet engine is missing).
* ``data/metrics/daily/YYYY-MM-DD.jsonl`` -- daily JSONL snapshots (UTC
  calendar day, one JSON object per line) for offline trend analysis.
* ``data/metrics/daily_summary.json`` -- per-day rollups (p50/p95/p99 latency,
  token + cost totals, tool-call and retry counts, silent-failure rate,
  top-5 ``error_class`` histogram) merged in place on every flush.

Command line usage::

    system metrics --window 7d
    system status --metrics-window 7d

Both print p50/p95/p99 latency, token and cost totals, mean tool-call and
retry counts, silent-failure rate, mean validation_score and the top-5
``error_class`` histogram for the requested window.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
from collections import Counter, defaultdict
from dataclasses import asdict,