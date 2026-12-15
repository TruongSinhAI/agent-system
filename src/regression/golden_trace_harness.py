```python
"""systemctl/golden_traces.py — golden-trace harvesting, baselines, and replay.

Every successful task execution already emits a structured trace record:

    {
      "task_id": "tsk_...", "started_at": "...", "duration_ms": 1234,
      "status": "success", "input": {...}, "outputs": {...},
      "tool_calls": [{"tool": "...", "args": {...}, "output": ..., "latency_ms": 12}],
      "trace_id": "...", "meta": {...}
    }

This module turns that stream into a regression harness:

  1. ``GoldenTraceHarvester`` samples ``N = 20`` successful traces per day out of
     the ~363-task daily stream, normalizes them (redaction + volatility
     stripping + canonical ordering) and writes fixture files to
     ``tests/golden_traces/<date>/<task_id>.json``.
  2. Baselines (inputs + expected outputs + tool-call expectations + the
     tolerance profile used) are stored in ``tests/golden_traces/baselines.jsonl``.
  3. ``systemctl replay --since 7d --fail-fast`` re-executes stored traces inside
     the sandbox and diffs replayed outputs against recorded baselines using
     per-field tolerance rules.
  4. ``--trace-diff`` is wired into the existing task runner so a single task can
     be diffed against its baseline immediately.
  5. ``ci_nightly_workflow()`` renders the nightly CI job that runs all of the above.

Public entry points:
    harvest_day, harvest_range, GoldenTraceHarvester, ReplayRunner, replay_cli,
    add_trace_flags, diff_outputs, load_tolerances, ci_nightly_workflow
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import dataclasses
import datetime as _dt
import fnmatch
import hashlib
import json
import math
import os
import random
import re
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

# ----------------------------------------------------------------