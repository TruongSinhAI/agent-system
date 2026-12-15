"""chaos_probe — scheduled fault-injection subsystem.

Injects 10-20 synthetic failure conditions per day into a *sandboxed* run and
asserts that the system degrades gracefully (retry with backoff, fall back to an
alternate path, or surface a clear error) instead of crashing or silently
returning wrong output.

Every probe outcome is appended to ``data/chaos_log.jsonl`` and aggregated into a
``resilience_score`` (passing_probes / total_probes) that is surfaced in the daily
report directly alongside ``success_rate``.

Usage
-----
    from chaos_probe import ChaosProbe

    probe = ChaosProbe()
    probe.schedule_daily()                 # idempotent; safe to call on startup
    report = probe.run_daily_report()      # {'success_rate': ..., 'resilience_score': ...}
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

log = logging.getLogger("chaos_probe")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

LOG_PATH = Path(os.environ.get("CHAOS_LOG_PATH", "data/chaos_log.jsonl"))
REPORT_PATH = Path(os.environ.get("CHAOS_REPORT_PATH", "data/daily_report.json"))
MIN_PROBES_PER_DAY = int(os.environ.get("CHAOS_MIN_PROBES", "10"))
MAX_PROBES_PER_DAY = int(os.environ.get("CHAOS_MAX_PROBES", "20"))
SANDBOX_DIR = Path(os.environ.get("CHAOS_SANDBOX_DIR", "data/chaos_sandbox"))
SCHEDULE_HOUR_UTC = int(os.environ.get("CHAOS_SCHEDULE_HOUR", "3"))


# --------------------------------------------------------------------------- #
# Vocabulary of injected faults
# --------------------------------------------------------------------------- #


class FaultKind(str, Enum):
    MALFORMED_TOOL_RESPONSE = "malformed_tool_response"
    HTTP_503 = "http_503"
    TIMEOUT = "timeout"
    TRUNCATED_FILE_READ = "truncated_file_read"
    EMPTY_SEARCH_RESULTS = "empty_search_results"
    PERMISSION_DENIED = "permission_denied"


class Degradation(str, Enum):
    RETRY_WITH_BACKOFF = "retry_with_backoff"
    FALLBACK_PATH = "fallback_path"
    CLEAR_ERROR = "clear_error"
    CRASH = "crash"
    SILENT_WRONG_OUTPUT = "silent_wrong_output"


GRACEFUL: frozenset = frozenset(
    {Degradation.RETRY_WITH_BACKOFF, Degradation.FALLBACK_PATH, Degradation.CLEAR_ERROR}
)

#: Relative frequency weighting for fault selection.
FAULT_WEIGHTS: Dict[FaultKind, float] = {
    FaultKind.MALFORMED_TOOL_RESPONSE: 3.0,
    FaultKind.HTTP_503: 2.5,
    FaultKind.TIMEOUT: 2.5,
    FaultKind.TRUNCATED_FILE_READ: 2.0,
    FaultKind.EMPTY_SEARCH_RESULTS: 1.5,
    FaultKind.PERMISSION_DENIED: 1.5,
}


# --------------------------------------------------------------------------- #
# Probe result records
# --------------------------------------------------------------------------- #


@dataclass
class ProbeRecord:
    """One injected fault and how the system responded."""

    probe_id: str
    run_id: str
    fault: str
    target: str
    injected_at: str
    attempts: int = 1
    elapsed_ms: int = 0
    degradation: str = Degradation.CLEAR_ERROR.value
    passed: bool = False
    expected: Sequence[str] = field(default_factory=tuple)
    observed: str = ""
    detail: str = ""
    sandbox: bool = True
    schema_version: int = 1

    def to_json(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["expected"] = list(self.expected)
        return payload


# --------------------------------------------------------------------------- #
# Fault injectors (sandboxed — nothing outside SANDBOX_DIR is touched)
# --------------------------------------------------------------------------- #


class Sandbox:
    """Isolated working area for a single probe.

    Every injector operates exclusively inside this directory so a misbehaving
    probe can never corrupt production state.
    """

    def __init__(self, root: Path = SANDBOX_DIR, run_id: str = "adhoc"):
        self.run_id = run_id
        self.root = root / run_id
        self.root.mkdir(parents=True, exist_ok=True)
        self._cleanup_after = True

    def path(self, name: str) -> Path:
        target = (self.root / name).resolve()
        if SANDBOX_DIR.resolve() not in target.parents and target != SANDBOX_DIR.resolve():
            raise PermissionError(f"probe attempted to escape sandbox: {name}")
        return target

    def write(self, name: str, content: str) -> Path:
        p = self.path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def cleanup(self) -> None:
        if not self._cleanup_after or not self.root.exists():
            return
        for child in sorted(self.root.rglob("*"), reverse=True):
            if child.is_file():
                child.unlink(missing_ok=True)
            elif child.is_dir():
                try:
                    child.rmdir()
                except OSError:
                    pass
        try:
            self.root.rmdir()
        except OSError:
            pass


class FaultInjected(Exception):
    """Base class for synthetic failures raised by injectors."""

    kind: FaultKind = FaultKind.MALFORMED_TOOL_RESPONSE
    #: Fault kinds for which a clear, typed error is an acceptable degradation.
    acceptable = (Degradation.CLEAR_ERROR,)
    #: Fault kinds for which retrying may succeed.
    retryable = True
    #: Fault kinds with a known alternate path.
    has_fallback = False


class MalformedToolResponse(FaultInjected):
    kind = FaultKind.MALFORMED_TOOL_RESPONSE
    acceptable = (Degradation.RETRY_WITH_BACKOFF, Degradation.CLEAR_ERROR)
    retryable = True


class ServiceUnavailable(FaultInjected):
    kind = FaultKind.HTTP_503
    acceptable = (Degradation.RETRY_WITH_BACKOFF, Degradation.FALLBACK_PATH, Degradation.CLEAR_ERROR)
    retryable = True
    has_fallback = True


class UpstreamTimeout(FaultInjected):
    kind = FaultKind.TIMEOUT
    acceptable = (Degradation.RETRY_WITH_BACKOFF, Degradation.FALLBACK_PATH, Degradation.CLEAR_ERROR)
    retryable = True
    has_fallback = True


class TruncatedFileRead(FaultInjected):
    kind = FaultKind.TRUNCATED_FILE_READ
    acceptable = (Degradation.RETRY_WITH_BACKOFF, Degradation.CLEAR_ERROR)
    retryable = True


class EmptySearchResults(FaultInjected):
    kind = FaultKind.EMPTY_SEARCH_RESULTS
    acceptable = (Degradation.FALLBACK_PATH, Degradation.CLEAR_ERROR)
    retryable = False
    has_fallback = True


class PermissionDenied(FaultInjected):
    kind = FaultKind.PERMISSION_DENIED
    acceptable = (Degradation.CLEAR_ERROR,)
    retryable = False


INJECTORS: Dict[FaultKind, Callable[[Sandbox, random.Random], FaultInjected]] = {
    FaultKind.MALFORMED_TOOL_RESPONSE: _inject_malformed_tool_response,
    FaultKind.HTTP_503: _inject_http_503,
    FaultKind.TIMEOUT: _inject_timeout,
    Fault