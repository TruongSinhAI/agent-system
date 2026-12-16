```python
#!/usr/bin/env python3
"""probes -- synthetic probe runner for the task pipeline.

Six hardcoded canary tasks (one per major task_type) exercise the pipeline on a
fixed schedule and compare each run against a recorded baseline.

    probes run --cron '0 */6 * * *'   # run on a schedule
    probes run --record               # seed/refresh baselines
    probes run --once                 # single immediate run

Results are appended to probes/history.jsonl. Any canary that regresses versus
its recorded baseline raises an alert (stderr + optional webhook).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import statistics
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

PROBES_DIR = Path(os.environ.get("PROBES_DIR", "probes"))
HISTORY_PATH = PROBES_DIR / "history.jsonl"
BASELINE_PATH = PROBES_DIR / "baselines.json"
ALERT_WEBHOOK = os.environ.get("PROBES_ALERT_WEBHOOK", "")

# Latency may drift this much above baseline before it counts as a regression.
LATENCY_TOLERANCE = float(os.environ.get("PROBES_LATENCY_TOLERANCE", "0.25"))
# A canary must fail this many consecutive runs before alerting (flap guard).
ALERT_AFTER_CONSECUTIVE = int(os.environ.get("PROBES_ALERT_AFTER", "1"))

# --------------------------------------------------------------------------- #
# Canary definitions
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Canary:
    """One hardcoded synthetic probe."""

    id: str
    task_type: str          # major task_type exercised by this canary
    path: str               # which pipeline path it drives
    payload: object         # input handed to the runner
    expect_status: str      # "ok" | "error" | "timeout" | "empty"
    expect_count: int       # expected number of result records
    min_payload_bytes: int = 0   # lower bound on produced payload size
    timeout_s: float = 30.0


CANARY_TASKS: Tuple[Canary, ...] = (
    # 1. normal path -- extraction
    Canary(
        id="extract-normal",
        task_type="extract",
        path="normal",
        payload={"text": "Invoice 4412, total $1,204.50, due 2024-03-01.", "fields": ["total", "due"]},
        expect_status="ok",
        expect_count=2,
    ),
    # 2. malformed-input path -- classification
    Canary(
        id="classify-malformed",
        task_type="classify",
        path="malformed-input",
        payload={"text": None, "labels": ["a", "b"], "__corrupt__": True},
        expect_status="error",
        expect_count=0,
    ),
    # 3. timeout path -- summarization
    Canary(
        id="summarize-timeout",
        task_type="summarize",
        path="timeout",
        payload={"text": "x" * 200_000, "max_tokens": 64, "__hang__": True},
        expect_status="timeout",
        expect_count=0,
        timeout_s=2.0,
    ),
    # 4. empty-result path -- routing
    Canary(
        id="route-empty",
        task_type="route",
        path="empty-result",
        payload={"items": [], "policy": "strict"},
        expect_status="empty",
        expect_count=0,
    ),
    # 5. large-payload path -- transformation
    Canary(
        id="transform-large",
        task_type="transform",
        path="large-payload",
        payload={"rows": [{"i": i, "v": i * 2} for i in range(20_000)], "op": "double"},
        expect_status="ok",
        expect_count=20_000,
        min_payload_bytes=200_000,
    ),
    # 6. normal path -- embedding (second task_type, healthy baseline)
    Canary(
        id="embed-normal",
        task_type="embed",
        path="normal",
        payload={"texts": ["alpha", "beta", "gamma"], "dim": 8},
        expect_status="ok",
        expect_count=3,
    ),
)

CANARY_BY_ID: Dict[str, Canary] = {c.id: c for c in CANARY_TASKS}

# --------------------------------------------------------------------------- #
# Synthetic pipeline (replace with the real runner in production)
# --------------------------------------------------------------------------- #


def run_canary(canary: Canary) -> Tuple[str, int, int, float]:
    """Execute one canary, returning (status, result_count, payload_bytes, elapsed)."""
    started = time.perf_counter()
    try:
        if canary.path == "malformed-input":
            if not isinstance(canary.payload.get("text"), str):
                raise ValueError("malformed payload: 'text' must be a string")
            return "ok", 1, 0, time.perf_counter() - started

        if canary.path == "timeout":
            time.sleep(canary.timeout_s + 0.5)
            return "timeout", 0, 0, time.perf_counter() - started

        if canary.path == "empty-result":
            return "empty", 0, 0, time.perf_counter() - started

        if canary.path == "large-payload":
            rows = canary.payload["rows"]
            out = [{"i": r["i"], "v": r["v"] * 2} for r in rows]
            blob = json.dumps(out).encode()
            return "ok", len(out), len(blob), time.perf_counter() - started

        # normal path
        if canary.task_type == "extract":
            count = len(canary.payload["fields"])
        elif canary.task_type == "embed":
            count = len(canary.payload["texts"])
        else:
            count = 1
        return "ok", count, 0, time.perf_counter() - started
    except Exception:
        return "error", 0, 0, time.perf_counter() - started


# --------------------------------------------------------------------------- #
# Baselines
# --------------------------------------------------------------------------- #


def load_baselines() -> Dict[str, dict]:
    if not BASELINE_PATH.exists():
        return {}
    try:
        return json.loads(BASELINE_PATH.read_text())
    except json.JSONDecodeError:
        print(f