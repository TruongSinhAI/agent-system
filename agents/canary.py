"""CanaryProbe — a scheduled regression probe for the agent runtime.

Runs every 30 minutes (cron ``*/30 * * * *``) and executes a fixed suite of
twelve known-hard synthetic tasks, each targeting a specific failure mode.
Every probe asserts an *expected outcome class*; the result is appended to
``logs/canary.jsonl``.  Any regression emits a ``canary_failed`` event carrying
the probe id and a structured diff between expected and actual behaviour.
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
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

CRON_SCHEDULE = "*/30 * * * *"          # every 30 minutes
LOG_PATH = Path(os.environ.get("CANARY_LOG", "logs/canary.jsonl"))
TIMEOUT_S = 30.0
MAX_TOOL_RETRIES = 3
MAX_JSON_DEPTH = 64
TOKEN_BUDGET = 12_000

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
