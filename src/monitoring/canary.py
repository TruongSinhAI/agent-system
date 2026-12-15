```python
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

Exposure:

  * ``--canary-report``  renders the latest run as JSON (exit code 0 green /
    1 red / 2 unknown), suitable for a cron-driven health check.
  * ``--canary-once``    runs the suite once and exits.
  * ``--canary-loop --interval 900`` runs the suite every 15 minutes.
  * ``monitoring_canary_last_green_at`` is exported as a unix timestamp metric
    (0.0 when the canary has never been green), alongside
    ``monitoring_canary_last_run_at``, ``monitoring_canary_green``,
    ``monitoring_canary_stale_seconds``, ``monitoring_canary_mismatch_streak``
    and ``monitoring_canary_probes_total``.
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