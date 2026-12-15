"""Probe Agent — scheduled canary suite for the task-execution pipeline.

Runs a small, configurable set of representative tasks (default 5–10) every
night, covering the highest-volume task types plus known edge paths:

  * empty input
  * malformed input
  * tool timeout
  * permission denied

Every probe asserts (a) the shape of the returned output and (b) a latency
budget.  Failures are written to the standard failure log so the existing
failure pipeline (alerting / ticketing / retry) activates without any new
wiring, and every run — pass or fail — is appended to
``data/probe_history.jsonl`` for trend charts.

Usage
-----
    python probe_agent.py --init-config          # write config/probes.yaml
    python probe_agent.py --list                 # show resolved suite
    python probe_agent.py                        # run the suite once
    python probe_agent.py --trend                # print latency/quality trend
    python probe_agent.py --daemon               # self-schedule nightly

Typical production wiring is a cron entry or systemd timer calling
``probe_agent.py`` once per night; ``--daemon`` is provided for containers
without a scheduler.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Config loading
# --------------------------------------------------------------------------- #

try:  # PyYAML is preferred but not mandatory (JSON config also accepted).
    import yaml  # type: ignore
except ImportError:  # pragma: no cover
    yaml = None


DEFAULT_CONFIG_PATH = Path("config/probes.yaml")
DEFAULT_HISTORY_PATH = Path("data/probe_history.jsonl")
DEFAULT_FAILURE_LOG = Path("logs/failures.jsonl")

DEFAULT_CONFIG_YAML = """\
# Probe Agent configuration.
#
# The suite is resolved at run time: `max_probes` highest-volume task types
# (from telemetry) plus every enabled edge-path probe below.  Keep the total
# between 5 and 10 so the nightly run stays