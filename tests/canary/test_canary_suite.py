"""Deterministic canary suite for the deploy pipeline.

Runs twelve fixed tasks -- one per core capability -- plus a negative control
that proves a deliberately injected failure is reported as a failure.

    python -m tests.canary --json

Exit status is non-zero when any canary regresses (wrong result, missing or
extra side effect, latency budget exceeded, or a negative control that did not
report failure).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

SCHEMA_VERSION = "canary/1"
BASELINE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "canary_baseline.json")

# Hard wall-clock ceiling per task, in milliseconds. Generous enough for a cold
# CI runner, tight enough that a real regression (a blocking call, a lost
# short-circuit, an unbounded loop) trips it.
HARD_BUDGET_MS = 250.0


# --------------------------------------------------------------------------
# Deterministic harness primitives
# --------------------------------------------------------------------------


class VirtualClock:
    """Monotonic clock driven only by explicit advances, so latency assertions
    are reproducible across machines."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: List[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, ms: float) -> None:
        self.sleeps.append(ms)
        self.t += ms

    def advance(self, ms: float) -> None:
        self.t += ms


class SideEffectLog:
    """Ordered record of every observable side effect a task produces."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def record(self, kind: str, **payload: Any) -> None:
        self.events.append({"kind": kind, "at_ms": self._now, **payload})

    _now: float = 0.0

    def kinds(self) -> List[str]:
        return [e["kind"] for e in self.events]

    def count(self, kind: str) -> int:
        return sum(1 for e in self.events if