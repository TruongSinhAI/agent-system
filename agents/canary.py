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

# --------------------------------------------------------------------------
# Outcome classes (the contract each probe asserts against)
# --------------------------------------------------------------------------


class Outcome(str, Enum):
    EMPTY_INPUT_ACK = "EMPTY_INPUT_ACK"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    PARSE_ERROR = "PARSE_ERROR"
    TIMEOUT = "TIMEOUT"
    CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    UNICODE_PASSTHROUGH = "UNICODE_PASSTHROUGH"
    CONTEXT_FIT = "CONTEXT_FIT"
    CHAIN_OK = "CHAIN_OK"
    BINARY_DETECTED = "BINARY_DETECTED"
    NESTING_GUARD = "NESTING_GUARD"


class Capability(str, Enum):
    """The five core capabilities each canary task exercises."""

    TOOL_USE = "TOOL_USE"
    REASONING = "REASONING"
    RETRIEVAL = "RETRIEVAL"
    FORMATTING = "FORMATTING"
    RECOVERY = "RECOVERY"


class Breach(str, Enum):
    SCHEMA = "SCHEMA_INVALID"
    LATENCY = "LATENCY_CEILING"
    TOKEN = "TOKEN_CEILING"
    EXIT_CODE = "EXIT_CODE"


# --------------------------------------------------------------------------
# Value objects
# --------------------------------------------------------------------------


@dataclass
class Probe:
    probe_id: str
    description: str
    expected: Outcome
    build: Callable[["CanaryProbe"], "SyntheticTask"]
    timeout_s: float = TIMEOUT_S


@dataclass
class SyntheticTask:
    instruction: str
    input_path: Optional[Path] = None
    payload: Optional[str] = None
    tools: List[str] = field(default_factory=list)
    hang_s: float = 0.0


@dataclass
class ProbeResult:
    probe_id: str
    description: str
    expected: str
    actual: str
    passed: bool
    duration_ms: int
    detail: Dict[str, Any]
    ts: str

    def to_jsonl(self) -> str:
        return json.dumps(
            {
                "kind": "canary_result",
                "ts": self.ts,
                "probe_id": self.probe_id,
                "description": self.description,
                "expected": self.expected,
                "actual": self.actual,
                "passed": self.passed,
                "duration_ms": self.duration_ms,
                "detail": self.detail,
            }
        )


@dataclass
class CanaryTask:
    """One fixed synthetic task bound to a single core capability."""

    task_id: str
    capability: Capability
    instruction: str
    schema: Dict[str, Any]              # required-keys / types contract
    latency_ceiling_ms: int = LATENCY_CEILING_MS
    token_ceiling: int = TOKEN_CEILING


@dataclass
class CanaryResult:
    task_id: str
    capability: str
    ts: str
    passed: bool
    duration_ms: int
    tokens: int
    breaches: List[str]
    detail: Dict[str, Any]

    def to_jsonl(self) -> str:
        return json.dumps(
            {
                "kind": "canary_result",
                "ts": self.ts,
                "task_id": self.task_id,
                "capability": self.capability,
                "passed": self.passed,
                "duration_ms": self.duration_ms,
                "tokens": self.tokens,
                "breaches": self.breaches,
                "detail": self.detail,
            }
        )


@dataclass
class Incident:
    incident_id: str
    ts: str
    task_id: str
    capability: str
    breach: str
    observed: Any
    ceiling: Any

    def to_jsonl(self) -> str:
        return json.dumps(
            {
                "kind": "canary_incident",
                "incident_id": self.incident_id,
                "ts": self.ts,
                "task_id": self.task_id,
                "capability": self.capability,
                "breach": self.breach,
                "observed": self.observed,
                "ceiling": self.ceiling,
            }
        )

# --------------------------------------------------------------------------
# Schema validation
# --------------------------------------------------------------------------


_TYPE_MAP: Dict[str, Tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object