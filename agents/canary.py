CanaryProbe — a scheduled regression probe for the agent runtime.

Runs every 30 minutes (cron ``*/30 * * * *``) and executes a fixed suite of
twelve known-hard synthetic tasks, each targeting a specific failure mode.
Every probe asserts an *expected outcome class*; the result is appended to
``logs/canary.jsonl``.  Any regression emits a ``canary_failed`` event carrying
the probe id and a structured diff between expected and actual behaviour.

On top of the probe suite this module hosts the **canary agent**: five fixed
synthetic tasks — one per core capability — executed on the same cron schedule
via ``system canary --schedule``.  Each canary asserts on three axes, not just
exit code:

* **output schema validity** — the payload must validate against the task's
  declared JSON schema (required keys, types, enum membership);
* **latency ceiling** — wall-clock duration must stay under ``LATENCY_CEILING_MS``;
* **token ceiling** — billed tokens must stay under ``TOKEN_CEILING``.

Results append to ``logs/canary.jsonl``.  Any ceiling breach opens an incident
entry in ``logs/canary_incidents.jsonl`` and downgrades the reported success
rate for the window to ``"degraded"``.  ``system canary --history`` renders a
7-day sparkline of per-day pass rates.

The canary agent additionally runs a **scheduled sweep** of eight
representative tasks — one per major ``task_type`` — pinned to deterministic
inputs with known expected outputs.  Every sweep records duration, token cost
and output correctness to ``knowledge/canary_history.jsonl``; a run that is
slower than 2x the historical p50 duration or whose output mismatches the
known-good output emits a ``regression`` event carrying a diff against the last
known-good run and auto-opens a triage entry.
"""

from __future__ import annotations

import json
import os
import stat
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

CRON_SCHEDULE = "*/30 * * * *"          # every 30 minutes
LOG_PATH = Path(os.environ.get("CANARY_LOG", "logs/canary.jsonl"))
INCIDENT_PATH = Path(os.environ.get("CANARY_INCIDENTS", "logs/canary_incidents.jsonl"))
TIMEOUT_S = 30.0
MAX_TOOL_RETRIES = 3
MAX_JSON_DEPTH = 64
TOKEN_BUDGET = 12_000

# Canary agent ceilings and history window
CANARY_TASK_COUNT = 5                   # one per core capability
LATENCY_CEILING_MS = 4_000
TOKEN_CEILING = 3_000
HISTORY_DAYS = 7
SPARKLINE_RAMP = "▁▂▃▄▅▆▇█"
DEGRADED = "degraded"
HEALTHY = "healthy"

# Canary agent scheduled sweep (one representative task per major task_type)
CANARY_AGENT_CRON = CRON_SCHEDULE       # every 30 minutes
CANARY_AGENT_TASK_COUNT = 8
CANARY_HISTORY_PATH = Path(os.environ.get("CANARY_HISTORY", "knowledge/canary_history.jsonl"))
TRIAGE_PATH = Path(os.environ.get("CANARY_TRIAGE", "logs/canary_triage.jsonl"))
REGRESSION_RATIO = 2.0                  # >2x p50 duration == regression
REGRESSION_EVENT = "regression"

# --------------------------------------------------------------------------
# Outcome classes (the contract each probe asserts against)
# --------------------------------------------------------------------------


class Outcome(str, Enum):
    EMPTY_INPUT_ACK = "