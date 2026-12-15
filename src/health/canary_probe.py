```python
#!/usr/bin/env python3
"""
canary_probe.py — Scheduled synthetic-task probe ("canary") for core capability health.

Runs 3-5 known-answer tasks every 15 minutes across the core capability classes:
  * tool_invocation
  * file_io
  * retrieval
  * multi_step_reasoning
  * error_handling

Each canary carries an expected-output assertion. Any failure is appended to
`logs/canary_failures.log` and surfaces in the `Canary Health` widget.

Ship / install a canary spec:

    sysctl canary --add --spec canaries/basic_tool_call.yaml

Other entry points:

    sysctl canary --list
    sysctl canary --run-once
    sysctl canary --widget
    sysctl canary --start
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import importlib
import json
import os
import re
import sys
import threading
import time
import traceback
import types
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CANARY_INTERVAL_SECONDS = 15 * 60  # every 15 minutes
CANARY_MIN_TASKS = 3
CANARY_MAX_TASKS = 5
FAILURE_LOG_PATH = Path("logs/canary_failures.log")
WIDGET_ID = "canary_health"
WIDGET_TITLE = "Canary Health"
SPEC_DIR = Path("canaries")

CAPABILITY_CLASSES: Tuple[str, ...] = (
    "tool_invocation",
    "file_io",
    "retrieval",
    "multi_step_reasoning",
    "error_handling",
)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ExpectedAssertion:
    """A known-answer expectation attached to a canary task."""

    kind: str  # equals | contains | regex | json_path | numeric_close | raises | sequence
    value: Any = None
    tolerance: float = 1e-6
    description: str = ""

    @classmethod
    def from_dict(cls,