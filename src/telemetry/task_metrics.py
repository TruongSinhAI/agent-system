```python
#!/usr/bin/env python3
"""
metrics.py -- per-task metrics collection for the agent runtime.

Records, for every task the agent executes:

  * duration_ms           wall-clock time from task start to task completion
  * token_in / token_out  prompt + completion tokens (streamed usage updates)
  * tool_calls            number of tool invocations
  * retries               number of retries (tool retries + whole-task retries)
  * cost_usd              derived from token_in/token_out and the model rate card
  * validation            result of the output-validation check (if any)
  * corrected             whether the user re-prompted / corrected within
                          CORRECTION_WINDOW_S seconds of completion
  * silent_failure        task was reported "success" but was immediately
                          corrected by the user
  * quality               heuristic 0-1 quality score (see `quality_score`)

Everything is persisted as JSON Lines to `metrics/tasks.jsonl` (append-only,
one record per task, flushed on every mutation so a crash never loses data).

CLI
---
    python metrics.py status --metrics
    python metrics.py status --metrics --json
    python metrics.py status --metrics --metrics-file metrics/tasks.jsonl
    python metrics.py start --task-id T1 --model gpt-4o
    python metrics.py complete --task-id T1 --status success

`status --metrics` prints p50/p95 duration, cost per task, quality mean and the
"silent failure" rate (tasks marked success but immediately corrected).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

DEFAULT_METRICS_PATH = Path(os.environ.get("AGENT_METRICS_PATH", "metrics/tasks.jsonl"))

#: A user message inside this window after task completion counts as a
#: correction / re-prompt signal.
CORRECTION_WINDOW_S = float(os.environ.get("AGENT_CORRECTION_WINDOW_S", "120"))

#: USD per 1K tokens, used to derive cost/task.  Override with AGENT_MODEL_RATES
#: as a JSON object, e.g. '{"gpt-4o": {"in": 0.0025, "out": 0.01}}'.
DEFAULT_MODEL_RATES: Dict[str, Dict[str, float]] = {
    "default": {"in": 0.002, "out": 0.008},
    "gpt-4o": {"in": 0.0025, "out": 0.01},
    "gpt-4o-mini": {"in": 0.00015, "out": 0.0006},
    "gpt-4.1": {"in": 0.002, "out": 0.008},
    "claude-3-5-sonnet": {"in": 0.003, "out": 0.015},
}

try:
    _ENV_RATES = json.loads(os.environ.get("AGENT_MODEL_RATES", "") or "null")
    if isinstance(_ENV_RATES, dict):
        DEFAULT_MODEL_RATES.update(_ENV_RATES)
except json.JSONDecodeError:
    pass

#: Phrases that strongly suggest the user is correcting / rejecting output.
_CORRECTION_PATTERNS = (
    r"\bthat(?:'s| is)? (?:not|wrong|incorrect)\b",
    r"\bno[,\s]",
    r"\bactually\b",
    r"\bi (?:said|asked|meant)\b",
    r"\byou missed\b",
    r"\bnot what i (?:asked|