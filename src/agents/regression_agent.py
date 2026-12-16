#!/usr/bin/env python3
"""
RegressionAgent — replay historical production tasks against the current
prompts / tools / models and diff the outcome against what was stored.

CLI
---
  agent replay --from metrics/daily/ --sample 25
  agent replay --report
  agent replay --install-cron
  agent replay --nightly            # the scheduled 02:00 job
  system regress --suite core       # nightly core suite (gates deploys)

Failures are appended to regression/failures.jsonl.
Suite regressions are appended to telemetry/regressions.jsonl and the process
exits non-zero when any tracked metric worsens by more than 20%.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime as _dt
import difflib
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

METRICS_DIR_DEFAULT = Path("metrics/daily")
FAILURES_PATH_DEFAULT = Path("regression/failures.jsonl")
SANDBOX_ROOT_DEFAULT = Path(".sandbox/regression")
CRON_TAG = "agent-replay"
CRON_SCHEDULE = "17 3 * * *"  # 03:17 daily

# Nightly scheduled regression agent -------------------------------------
NIGHTLY_CRON_TAG = "agent-regression-nightly"
NIGHTLY_CRON_SCHEDULE = "0 2 * * *"  # 02:00 daily
NIGHTLY_WINDOW_H = 24               # pull the last 24h of task records
NIGHTLY_PER_TYPE = 5                # 5 slowest + 5 most expensive per type
REPORTS_DIR_DEFAULT = Path("reports")
SCHEDULER_CONFIG_DEFAULT = Path("scheduler/config.json")
LATENCY_BLOWUP_FACTOR = 2.0         # replay latency > 2x recorded => blowup
COST_INCREASE_FACTOR = 1.25         # replay cost > 1.25x recorded => increase

# `system regress --suite core` ------------------------------------------
CORE_SUITE_NAME = "core"
TELEMETRY_BASELINES_DEFAULT = Path("telemetry/baselines/latest.json")
TELEMETRY_REGRESSIONS_DEFAULT = Path("telemetry/regressions.jsonl")
FIXTURES_DIR_DEFAULT = Path("telemetry/fixtures")
CORE_TOP_TYPES = 20                 # 20 highest-frequency task_types
CORE_TODAY_TASKS = 195              # today's recorded task volume
CORE_WORSENING_THRESHOLD = 0.20     # >20% worse than baseline => regression
CORE_METRICS = ("duration_ms", "token_count", "tool_call_count")


@dataclass
class RegressionConfig:
    metrics_dir: Path = METRICS_DIR_DEFAULT
    failures_path: Path = FAILURES_PATH_DEFAULT
    sandbox_root: Path = SANDBOX_ROOT_DEFAULT
    sample_size: int = 25
    seed: Optional[int] = None
    timeout_s: int = 120
    keep_sandbox: bool = False
    diff_context_lines: int = 3
    reports_dir: Path = REPORTS_DIR_DEFAULT
    scheduler_config: Path = SCHEDULER_CONFIG_DEFAULT
    nightly_window_h: int = NIGHTLY_WINDOW_H
    nightly_per_type: int = NIGHTLY_PER_TYPE
    latency_blowup_factor: float = LATENCY_BLOWUP_FACTOR
    cost_increase_factor: float = COST_INCREASE_FACTOR
    # core suite
    baselines_path: Path = TELEMETRY_BASELINES_DEFAULT
    regressions_path: Path = TELEMETRY_REGRESSIONS_DEFAULT
    fixtures_dir: Path = FIXTURES_DIR_DEFAULT
    top_types: int = CORE_TOP_TYPES
    worsening_threshold: float = CORE_WORSENING_THRESHOLD


# --------------------------------------------------------------------------
# Task records
# --------------------------------------------------------------------------

@dataclass
class HistoricalTask:
    """One recorded production task, exactly as it was executed then."""
    task_id: str
    task_type: str
    recorded_at: str
    model: str
    prompt_version: str
    tools: List[str]
    inputs: Dict[str, Any]
    expected_outcome: Dict[str, Any]
    source_file: str = ""
    latency_ms: int = 0
    cost_usd: float = 0.0

    @property
    def fingerprint(self) -> str:
        blob = json.dumps(
            {"id": self.task_id, "type": self.task_type, "in": self.inputs},
            sort_keys=True,
        ).encode()
        return hashlib.sha1(blob).hexdigest()[:12]

    @property
    def prompt_sha(self) -> str:
        return hashlib.sha1(self.prompt_version.encode()).hexdigest()[:12]

    @property
    def tool_sha(self) -> str:
        blob = "\n".join(sorted(self.tools)).encode()
        return hashlib.sha1(blob).hexdigest()[:12]


def _load_json_records(path: Path) -> Iterator[Dict[str, Any]]:
    if path.suffix in (".jsonl", ".ndjson"):
        with path.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as exc:
                    print(f"[warn] {path}:{lineno} unreadable: {exc}", file=sys.stderr)
    elif path.suffix == ".json":
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            for row in data.get("tasks", data.get("records", [])):
                yield row
        elif isinstance(data, list):
            for row in data:
                yield row
    else:
        print(f"[warn] {path}: unsupported record file", file