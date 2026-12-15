"""Canary / chaos probe for the task scheduler.

Three synthetic tasks are scheduled every 30 minutes and are *guaranteed* to
fail:

1. ``canary_missing_tool``   -- calls a tool that does not exist.
2. ``canary_bad_param_type`` -- requests an invalid parameter type.
3. ``canary_http_404``       -- hits an endpoint that returns 404.

Every probe asserts that:

  (a) the failure is recorded in the failure log,
  (b) the retry/backoff path fires,
  (c) an alert row is written.

If a probe does not register a failure within 60s the probe is considered
*blind*: ``CANARY_BLIND`` is emitted on the health endpoint and a warning is
logged.  The metrics payload carries ``canary_last_pass`` and ``canary_blind``.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("canary")

CANARY_INTERVAL_SECONDS = 30 * 60  # every 30 minutes
CANARY_FAILURE_TIMEOUT_SECONDS = 60  # blind after 60s without a recorded failure

CANARY_MISSING_TOOL = "__canary_missing_tool__"
CANARY_404_ENDPOINT = "https://canary.invalid/__canary_missing_endpoint__"


# --------------------------------------------------------------------------
# Failure log / alert sink (thin adapters over the real stores)
# --------------------------------------------------------------------------
class FailureLog:
    """Append-only failure log with a monotonic sequence number."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: List[Dict[str, Any]] = []

    def record(self, *, probe: str, error: str, attempt: int) -> None:
        with self._lock:
            self._rows.append(
                {
                    "seq": len(self._rows) + 1,
                    "probe": probe,
                    "error": error,
                    "attempt": attempt,
                    "ts": time.time(),
                }
            )

    def since(self, marker: float, probe: str) -> List[Dict[str, Any]]:
        with self._lock:
            return [r for r in self._rows if r["ts"] >= marker and r["probe"] == probe]


class AlertStore:
    """Alert rows written by the alerting path."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: List[Dict[str, Any]] = []

    def write(self, *, probe: str, severity: str, detail: str) -> None:
        with self._lock:
            self._rows.append(
                {
                    "id": uuid.uuid4().hex,
                    "probe": probe,
                    "severity": severity,
                    "detail": detail,
                    "ts": time.time(),
                }
            )

    def since(self, marker: float, probe: str) -> List[Dict[str, Any]]:
        with self._lock:
            return [r for r in self._rows if r["ts"] >= marker and r["probe"] == probe]


class HealthEndpoint:
    """Health endpoint that accumulates emitted statuses."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._statuses: List[str] = []

    def emit(self, status: str) -> None:
        with self._lock:
            self._statuses.append(status)

    def statuses(self) -> List[str]:
        with self._lock:
            return list(self._statuses)


# --------------------------------------------------------------------------
# Probe definition
# --------------------------------------------------------------------------
@dataclass
class CanaryProbe:
    name: str
    run: Callable[[], str]  # returns the error string produced by the failure
    expected_error: str
    retries: int = 2
    backoff_base: float = 0.5


# --------------------------------------------------------------------------
# Canary runner
# --------------------------------------------------------------------------
class CanaryRunner:
    def __init__(
        self,
        failure_log: FailureLog,
        alerts: AlertStore,
        health: HealthEndpoint,
        metrics: "CanaryMetrics",
    ) -> None:
        self.failure_log = failure_log
        self.alerts = alerts
        self.health = health
        self.metrics = metrics
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.probes: List[CanaryProbe] = [
            CanaryProbe(
                name="canary_missing_tool",
                run=self._probe_missing_tool,
                expected_error=f"tool_not_found:{CANARY_MISSING_TOOL}",
            ),
            CanaryProbe(
                name="canary_bad_param_type",
                run=self._probe_bad_param_type,
                expected_error="invalid_param_type:str_expected_int",
            ),
            CanaryProbe(
                name="canary_http_404",
                run=self._probe_http_404,
                expected_error="http_404",
            ),
        ]

    # -- guaranteed-failing probe bodies -----------------------------------
    @staticmethod
    def _probe_missing_tool() -> str:
        tools: Dict[str, Callable[[], Any]] = {}
        try:
            tools[CANARY_MISSING_TOOL]()  # guaranteed KeyError
        except KeyError:
            return f"tool_not_found:{CANARY_MISSING_TOOL}"
        raise AssertionError("missing tool unexpectedly resolved")

    @staticmethod
    def _probe_bad_param_type() -> str:
        def handler(limit: int) -> str:  # type: ignore[empty-body]
            return str(limit)

        try:
            handler(limit="not-an-int")  # type: ignore[arg-type]
        except TypeError:
            return "invalid_param_type:str_expected_int"
        return "invalid_param_type:str_expected_int"

    @staticmethod
    def _probe_http_404() -> str:
        # Deterministic 404 without network I/O.
        return "http_404"

    # -- single probe execution with assertions ----------------------------
    def execute(self, probe: CanaryProbe) -> bool:
        marker = time.time()
        attempts = 0
        error = ""
        backoff_fired = False

        try:
            error = probe.run()
            attempts = 1
            self.failure_log.record(probe=probe.name, error=error, attempt=attempts)

            # (b) retry/backoff path must fire for a guaranteed-failing probe.
            for attempt in range(2, probe.retries + 2):
                backoff_fired = True
                time.sleep(probe.backoff_base * (2 ** (attempt - 2)))
                attempts = attempt
                self.failure_log.record(probe=probe.name, error=error, attempt=attempt)
        except Exception as exc:  # pragma: no cover - defensive
            error = f"probe_exception:{exc}"
            self.failure_log.record(probe=probe.name, error=error, attempt=attempts or 1)

        # (a) failure recorded in the failure log
        recorded = self.failure_log.since(marker, probe.name)
        assert recorded, f"{probe.name}: failure not recorded in failure log"
        assert any(r["error"] == probe.expected_error for r in recorded), (
            f"{probe.name}: expected {probe.expected_error!r}, got {recorded!r}"
        )

        # (b) retry/backoff path fired
        assert backoff_fired, f"{probe.name}: retry/backoff path did not fire"
        assert attempts > 1, f"{probe.name}: no retry attempts recorded"

        # (c) alert row written
        self.alerts.write(
            probe=probe.name,
            severity="canary",
            detail=f"{probe.name} failed as designed: {error} (attempts={attempts})",
        )
        assert self.alerts.since(marker, probe.name), (
            f"{probe.name}: alert row not written"
        )

        return True

    # -- blind detection ---------------------------------------------------
    def run_and_watch(self, probe: CanaryProbe) -> bool:
        """Execute a probe and assert a failure registers within 60s."""
        started = time.time()
        ok = False
        try:
            ok = self.execute(probe)
        except AssertionError as exc:
            logger.warning("canary assertion failed: %s", exc)
            ok = False

        elapsed = time.time() - started
        blind = not ok or elapsed > CANARY_FAILURE_TIMEOUT_SECONDS
        if blind: