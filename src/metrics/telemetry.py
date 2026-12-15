```python
"""Per-task structured telemetry collection, persistence, and aggregation.

Every task executed by the system is instrumented with:

  * ``task_type``
  * ``input_token_count`` / ``output_token_count``
  * ``wall_clock_duration_ms``
  * ``tool_call_count``
  * ``retry_count``
  * ``retrieval_hit`` (bool) and ``kb_entry_ids`` (the KB entries that were
    actually retrieved and injected into the prompt)
  * ``success`` and ``cost_usd`` (used by ``cost_per_success()``)

Storage
-------
Records are buffered in memory and flushed to append-only Parquet files laid
out as a date-partitioned dataset::

    metrics/telemetry/date=2024-05-17/telemetry-<uuid>.parquet

Only the most recent ``RETENTION_DAYS`` (90) partitions are kept; older
partitions are pruned on every ``flush()`` / ``prune()`` call.

Aggregation helpers
-------------------
``TaskTelemetry.by_task_type()``, ``TaskTelemetry.p50_p95_duration()``
(+ the ``p50_duration()`` / ``p95_duration()`` shorthands) and
``TaskTelemetry.cost_per_success()`` are the single source of truth consumed
by the dashboard and by ``kb stats``.

CLI
---
    system telemetry report [--window 7d] [--task-type X] [--format table|json|csv]
    system telemetry prune
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "TaskRecord",
    "TaskSpan",
    "TaskTypeStats",
    "TaskTelemetry",
    "parse_window",
    "build_report",
    "render_report",
    "kb_stats",
    "main",
    "register",
]

DEFAULT_ROOT = Path("metrics/telemetry")
ENV_ROOT = "SYSTEM