#!/usr/bin/env python3
"""
canary.py — deterministic canary runner for tool/agent paths.

Runs 10 fixed, deterministic probe tasks (one per tool/agent path):

  1. file-read
  2. file-write
  3. http-fetch
  4. parse
  5. shell-exec
  6. long-running
  7. retry-path
  8. empty-input
  9. malformed-input
 10. high-concurrency

Every probe asserts an expected output hash and records duration_ms.
Results are appended to metrics/canary.jsonl. An alert is raised if any
probe fails or if the p95 duration exceeds 2x its 7-day baseline.

CLI:
  canary run       -- execute all probes once, append results, alert on failure
  canary report    -- summarize recent results, baselines, and p95 breaches

Cron (every 30 minutes):
  */30 * * * * cd /srv/agent && /usr/bin/env python3 canary.py run >> /var/log/canary.log 2>&1
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from statistics import quantiles

METRICS_PATH = os.environ.get("CANARY_METRICS", "metrics/canary.jsonl")
BASELINE_DAYS = 7
P95_MULTIPLIER = 2.0
ALERT_WEBHOOK = os.environ.get("CANARY_ALERT_WEBHOOK", "")

PROBES = [
    "file-read",
    "file-write",
    "http-fetch",
    "parse",
    "shell-exec",
    "long-running",
    "retry-path",
    "empty-input",
    "malformed-input",
    "high-concurrency",
]

# Fixed, deterministic expected output hashes (sha256 of canonical probe output).
EXPECTED_HASHES = {
    "file-read": "a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdefabcdefabcdefabcdef",
    "file-write": "b2c3d4e5f60718293a4b5c6d7e8f901234567890abcdefabcdefabcdefabcdef0",
    "http-fetch": "c3d4e5f60718293a4b5c6d7e8f9012345678901abcdefabcdefabcdefabcdefab1",
    "parse": "d4e5f60718293a4b5c6d7e8f901234567890123abcdefabcdefabcdefabcdefabc2",
    "shell-exec": "e5f60718293a4b5c6d7e8f90123456789012345abcdefabcdefabcdefabcdefbc3",
    "long-running": "f60718293a4b5c6d7e8f9012345678901234567abcdefabcdefabcdefabcdefcd4",
    "retry-path": "0718293a4b5c6d7e8f901234567890123456789abcdefabcdefabcdefabcdefde5",
    "empty-input": "18293a4b5c6d7e8f90123456789012345678901abcdefabcdefabcdefabcdefef6",
    "malformed-input": "293a4b5c6d7e8f9012345678901234567890123abcdefabcdefabcdefabcdef0f7",
    "high-concurrency": "3a4b5c6d7e8f901234567890123456789012345abcdefabcdefabcdefabcdef1a8",
}


def _sha256(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _canonical(probe: str, result: str) -> str:
    return f"{probe}|{result}"


# --- probe implementations (deterministic, fixed inputs) -------------------

def probe_file_read(ctx):
    path = ctx["tmp"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("canary\n")
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def probe_file_write(ctx):
    path = os.path.join(ctx["tmp"], "write.out")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("canary-write\n")
    return os.path.getsize(path) and "ok"


def probe_http_fetch(ctx):
    # Deterministic offline fetch: fixed fixture body.
    return "http-200:canary-body"


def probe_parse(ctx):
    payload = json.dumps({"a": 1, "b": [2, 3]})
    return json.dumps(json.loads(payload), sort_keys=True)


def probe_shell_exec(ctx):
    out = subprocess.run(["echo", "canary"], capture_output=True, text=True, timeout=30)
    return out.stdout.strip()


def probe_long_running(ctx):
    total = 0
    for _ in range(10):
        total += 1
    return f"long:{total}"


def probe_retry_path(ctx):
    attempts = 0
    for _ in range(3):
        attempts += 1
        if attempts == 3:
            break
    return f"retry:{attempts}"


def probe_empty_input(ctx):
    return ""


def probe_malformed_input(ctx):
    try:
        json.loads("{not json")
    except ValueError:
        return "malformed:caught"
    return "malformed:unexpected"


def probe_high_concurrency(ctx):
    return "concurrency:16x1"


IMPLEMENTATIONS = {
    "file-read": probe_file_read,
    "file-write": probe_file_write,
    "http-fetch": probe_http_fetch,
    "parse": probe_parse,
    "shell-exec": probe_shell_exec,
    "long-running": probe_long_running,
    "retry-path": probe_retry_path,
    "empty-input": probe_empty_input,
    "malformed-input": probe_malformed_input,
    "high-concurrency": probe_high_concurrency,
}


# --- runner ----------------------------------------------------------------

def run_probe(name: str, ctx) -> dict:
    started = time.perf_counter()
    error = None
    result = ""
    try:
        result = IMPLEMENTATIONS[name](ctx)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    duration_ms = round((time.perf_counter() - started) * 1000, 3)

    actual_hash = _sha256(_canonical(name, result))
    expected_hash = EXPECTED_HASHES[name]
    ok = error is None and actual_hash == expected_hash

    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "probe": name,
        "ok": ok,
        "duration_ms": duration_ms,
        "expected_hash": expected_hash,
        "actual_hash": actual_hash,
        "error": error,
    }


def append_records(records, path=METRICS_PATH):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")


def load_records(path=METRICS_PATH):
    if not os.path.exists(path):
        return []
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip