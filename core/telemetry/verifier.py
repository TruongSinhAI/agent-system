"""Execution verification + telemetry layer.

Adds a post-execution verification stage and per-task telemetry to the task
runner pipeline.

Per task we record:
  * duration_ms
  * token_in / token_out
  * tool_calls
  * retry_count
  * confidence  -- derived from three independent signals:
        (a) did the task declare *machine-checkable* exit criteria?
        (b) were those criteria actually evaluated after execution?
        (c) was the output self-consistent?

Status vocabulary is deliberately narrow:

  success             every declared criterion was evaluated and passed, and
                      the output passed the self-consistency check.
  unverified_success  the task reported success, but at least one thing that
                      matters could not be checked (no criteria declared,
                      criteria present but unevaluated/unevaluable, or the
                      output failed self-consistency).
  failure             the task reported failure, or a declared criterion was
                      evaluated and failed.

Anything that cannot be checked is *never* promoted to `success`; it is
emitted as `unverified_success` and written to `telemetry/events.jsonl`.

A weekly job (`WeeklyMeasurementGapJob`) aggregates those events and flags any
category whose unverified_success ratio exceeds 30% as a *measurement gap* --
i.e. the category is producing results we cannot trust because we did not
build checks for it.

CLI:
    python execution_telemetry.py weekly-report [--now ISO8601] [--window-days 7]
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

SCHEMA_VERSION = "1.1.0"

EVENTS_PATH = Path("telemetry") / "events.jsonl"
GAPS_PATH = Path("telemetry") / "measurement_gaps.json"

# ---------------------------------------------------------------------------
# Statuses
# ---------------------------------------------------------------------------

STATUS_SUCCESS = "success"
STATUS_UNVERIFIED_SUCCESS = "unverified_success"
STATUS_FAILURE = "failure"

TERMINAL_STATUSES = (STATUS_SUCCESS, STATUS_UNVERIFIED_SUCCESS