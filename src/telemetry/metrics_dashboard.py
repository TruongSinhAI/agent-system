```python
#!/usr/bin/env python3
"""
metrics/report.py

`metrics report --window 7d`

Renders the operational dashboard for the task runner. Five panels:

  1. Binary success rate          (legacy panel, retained for continuity)
  2. Latency percentiles          p50 / p95 / p99 per task_type
  3. Retry & recovery             tasks that eventually succeeded after >1 attempt
  4. Throughput histogram         completions bucketed by hour, batch spikes flagged
  5. KB coverage heat strip       knowledge-base coverage per task_type

Every report run appends a compact snapshot to metrics/history.jsonl so that
week-over-week trends remain comparable.

Usage:
    metrics report --window 7d
    metrics report --window 24h --format json
    metrics report --window 7d --no-color --quiet
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_HISTORY_PATH = Path("metrics/history.jsonl")
HISTORY_SCHEMA_VERSION = 1

WINDOWS: Dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "3d": timedelta(days=3),
    "7d": timedelta(days=7),
    "14d": timedelta(days=14),
    "30d": timedelta(days=30),
}

PERCENTILES: Tuple[float, ...] = (50.0, 95.0, 99.0)

# Heat strip ramp, dark -> light. Index 0 == 0% coverage, last == 100%.
HEAT_RAMP = " .:-=+*#%@"

# A bucket is a "spike" when it exceeds this multiple of the mean bucket count.
SPIKE_MULTIPLIER = 2.5
# ...and the bucket must also clear this absolute floor so quiet systems
# don't flag noise