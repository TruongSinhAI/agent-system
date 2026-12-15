"""monitoring/canary.py — failure-path self-test ("canary") for the agent runtime.

The canary exists to prove that the failure path is still wired up correctly.
Happy-path smoke tests go green when everything works; they say nothing about
whether error classification, timeout enforcement, or tool dispatch failures
are still being *recorded*.  When those subsystems rot, the canary is what
notices.

Every 15 minutes the canary runs a fixed, deterministic suite of three probe
tasks:

  1. ``probe.tool-calling``   -> a well-formed tool call that must return a
                                 payload of the declared shape
  2. ``probe.long-context``   -> a long-context summarisation call that must
                                 return a truncated, shape-conformant result
  3. ``probe.malformed-input``-> a malformed tool call that must be rejected
                                 by the schema validator
                                 (``SchemaViolationError``)

Each probe declares its own expected *output shape* (and, for the
malformed-input probe, its expected error class).  A probe "passes" when the
observed payload matches that shape, or — for negative probes — when the task
fails with the expected error class.  A canary run is *green* only when every
probe passes.

Two consecutive mismatching runs are an alert condition: the runner writes
``.ledger/canary_alert.json`` and emits a notification through the configured
hook (stderr by default).  The first mismatch only bumps the streak counter.

The probe definitions live in ``canary/probes.yaml`` so they are
version-controlled and editable without code changes; the suite falls back to
``DEFAULT_PROBES_YAML`` when that file is absent.

Daily synthetic self-test
-------------------------

On top of the probe suite, a *scheduled self-test* injects five known-outcome
synthetic tasks through the real execution path once every 24 hours
(``SELF_TEST_INTERVAL_SECONDS``), so that the success detector itself is
exercised against ground truth rather than only against shape assertions:

  1. ``self-test.passing``          -> must be classified ``SUCCESS``
  2. ``self-test.bad-input``        -> must be classified ``BAD_INPUT``
  3. ``self-test.timeout``          -> must be classified ``TIMEOUT``
  4. ``self-test.empty-result``     -> must be classified ``EMPTY_RESULT``
  5. ``self-test.malformed-payload``-> must be classified ``MALFORMED_PAYLOAD``

Each task is executed exactly as a real task would be (same dispatcher, same
timeout enforcement, same schema validation); only the *expected* verdict is
supplied up front.  The success detector's classification is then compared
against that expectation.  Any mismatch raises an alert and flips
``monitoring.self_test.status`` to ``DEGRADED``; a fully agreeing run leaves
the status ``HEALTHY``.  Every self-test run is appended as one JSON object
per line to ``metrics/canary.jsonl`` and the current status is surfaced in the
dashboard header next to the probe-suite verdict.

Exposure:

  * ``--canary-report``  renders the latest run as JSON (exit code 0 green /
    1 red / 2 unknown), suitable for a cron-driven health check.
  * ``--canary-once``    runs the suite once and exits.
  * ``--canary-loop --interval 900`` runs the suite every 15 minutes.
  * ``--canary-self-test`` runs the five-task synthetic self-test once and
    exits (exit code 0 when every verdict agrees, 1 on any mismatch).
  * ``monitoring_canary_last_green_at`` is exported as a unix timestamp metric
    (0.0 when the canary has never been green), alongside
    ``monitoring_canary_last_run_at``, ``monitoring_canary_green``,
    ``monitoring_canary_stale_seconds``, ``monitoring_canary_mismatch_streak``
    and ``monitoring_canary_probes_total``.
  * ``monitoring_self_test_status`` is exported as 1.0 when
    ``monitoring.self_test.status`` is ``DEGRADED`` and 0.0 otherwise, with
    ``monitoring_self_test_last_run_at`` and
    ``monitoring_self_test_verdicts_total`` alongside it.
  * ``check_canary_alert()`` raises ``CanaryAlert`` when the canary has not run
    green within ``CANARY_ALERT_AFTER_SECONDS`` (default 60 minutes), which
    covers both "run went red" and "scheduler died and never ran at all".

Usage:
    python -m monitoring.canary --canary-report
    python -m monitoring.canary --canary-once
    python -m monitoring.canary --canary-loop --interval 900
    python -m monitoring.canary --canary-self-test
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

SELF_TEST_INTERVAL_SECONDS = 86_400
SELF_TEST_METRICS_PATH = Path("metrics/canary.jsonl")


class SelfTestStatus(Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"


@dataclass(frozen=True)
class SyntheticTask:
    """A known-outcome task injected through the real execution path."""

    id: str
    description: str
    expected_verdict: str
    payload: dict[str, Any]
    timeout_seconds: float | None = None


SELF_TEST_TASKS: tuple[SyntheticTask, ...] = (
    SyntheticTask(
        id="self-test.passing",
        description="well-formed call that returns the declared payload",
        expected_verdict="SUCCESS",
        payload={"tool": "echo", "args": {"text": "canary-ok"}},
    ),
    SyntheticTask(
        id="self-test.bad-input",
        description="call with an out-of-range argument the validator rejects",
        expected_verdict="BAD_INPUT",
        payload={"tool": "echo", "args": {"text": "x", "limit": -1}},
    ),
    SyntheticTask(
        id="self-test.timeout",
        description="call that outlives its declared timeout budget",
        expected_verdict