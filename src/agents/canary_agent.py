```python
#!/usr/bin/env python3
"""
canary_probe.py — Scheduled canary / chaos probe for the failure-detection path.

Purpose
-------
Failure-detection code is the one part of a system that rarely gets exercised
in production: it only runs when something is already broken.  This module
periodically *injects* known-bad synthetic tasks so the detection path is
validated continuously rather than assumed.

Every run (default: every 30 minutes) injects 3 synthetic tasks whose inputs
are guaranteed to fail in a specific, known way:

  * missing file            -> FileNotFoundError        (class: missing_file)
  * malformed JSON payload  -> json.JSONDecodeError     (class: malformed_json)
  * tool timeout            -> ToolTimeoutError         (class: tool_timeout)
  * permission-denied path  -> PermissionError          (class: permission_denied)

For each injected task we assert that the system under test (SUT) reports a
failure *and* that it reports the correct error class.  Results are appended to
``canary_log.jsonl`` (one JSON object per probe, plus one run-summary object).
A ``detection_health`` widget is rendered showing true-positive /
false-negative counts, and an alert fires when any injected failure is recorded
as a success (false negative) on 2 consecutive runs.

Usage
-----
    # single run, print widget, append to canary_log.jsonl
    python canary_probe.py --once

    # run forever on a 30 minute cadence
    python canary_probe.py --schedule

    # emit machine-readable widget payload for a dashboard
    python canary_probe.py --once --widget-json widget.json

    # wire to a real system under test and page on alert
    python canary_probe.py --schedule \
        --runner-module myapp.probe_adapter \
        --runner-factory build_runner \
        --alert-webhook https://hooks.internal/alerts
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import importlib
import json
import os
import sys
import time
import traceback
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List