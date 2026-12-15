I'll create the friction instrumentation module.

```python
"""Silent-failure instrumentation for learning-signal capture.

Hard failures are a poor learning signal: most friction is invisible because
agents retry, time out, self-correct, or get patched by a human, and the task
still reports success. This module measures that invisible friction instead.

Five friction events are tracked per task:

    1. retries              internal retries of the task itself
    2. timeouts_retried     tool timeouts that were retried
    3. validation_warnings  output-validation warnings that were auto-corrected
    4. human_overrides      human overrides / manual edits after completion
    5. slow                 duration exceeding 2x the p50 for that task type

Each task emits a single `friction_score` in 0-10 to
`data/telemetry/friction.jsonl`.

CLI:
    friction report --window 7d          top 10 highest-friction task types
    friction watch  --threshold 5        queue high-friction tasks for capture

Public API:
    FrictionCollector   in-process event accumulator
    record_task(...)    score and append one task record
    record_override(...)  append a post-completion amendment
    instrument(...)     decorator/context manager wiring a collector to timing
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import os
import re
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

SCHEMA_VERSION = 1

REPO_ROOT = Path(__file__).resolve().parent.parent
TELEMETRY_DIR = Path(os.environ.get("FRICTION_TELEMETRY_DIR", REPO_ROOT / "data" / "telemetry"))
FRICTION_PATH = Path(os.environ.get("FRICTION_LOG", TELEMETRY_DIR / "friction.jsonl"))
QUEUE_PATH = Path(os.environ.get("FRICTION_QUEUE", TELEMETRY_DIR / "knowledge_queue.jsonl"))
BASELINE_PATH = Path(os.environ.get("FRICTION_BASELINES", TELEMETRY_DIR / "baselines.json"))

# Per-event scoring weights and contribution caps. Caps keep