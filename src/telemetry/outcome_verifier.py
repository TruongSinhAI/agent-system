"""
outcome_verifier.py

Independent post-task outcome verification.

Rationale
---------
A 100.0% success rate with 0 failures across 282 daily tasks over 7 days is
statistically more likely to indicate a *missing verification layer* than
genuine perfection. Trusting an executor's exit status alone conflates
"the process returned 0" with "the task actually did what it promised".

This module adds an `OutcomeVerifier` that runs *after* every task and
independently confirms completion:

  1. expected output artifacts / side effects are checked for existence
     (and freshness / non-emptiness),
  2. a task-type-specific assertion is run (file exists and is non-empty,
     HTTP 200 on the target, JSON-schema validation on structured output, ...),
  3. a three-valued result is emitted: `success` | `unverified` | `failed`.

`unverified` is a first-class state in `MetricsPipeline` and is surfaced on
`render_dashboard`, so the *true* success rate becomes measurable:

    naive_success_rate      = success / all
    verified_success_rate   = success / (success + failed)
    verification_coverage   = (success + failed) / all
    unverified_rate         = unverified / all          <-- the blind spot

A perfect-looking `naive_success_rate == 1.0` with `failed == 0` is explicitly
flagged on the dashboard as "verification gap" rather than celebrated.
"""

from __future__ import annotations

import fnmatch
import glob as globlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    "Outcome",
    "CheckStatus",
    "CheckResult",
    "ArtifactSpec",
    "VerificationContext",
    "VerificationResult",
    "AssertionRegistry",
    "OutcomeVerifier",
    "MetricsPipeline",
    "render_dashboard",
]


# --------------------------------------------------------------------------
# Three-valued outcome
# --------------------------------------------------------------------------
class Outcome(str, Enum):