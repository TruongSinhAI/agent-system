# `src/system/telemetry.py`

```python
"""Per-task telemetry collection, persistence, and reporting.

Records, for every task executed by the system:

  * task_type
  * input token count / output token count
  * wall-clock duration
  * tool calls made and retrieval calls made
  * retry count
  * human-intervention flag
  * `verified` boolean (was the result independently verified?)

Records are persisted append-only to ``metrics/telemetry.sqlite``.

Reporting
---------
    system metrics report [--window 7d] [--trend] [--task-type X] [--format table|json|csv]

Emits a table of task_type -> count, p50/p95 duration, avg tokens,
success rate, and verification rate.  ``--trend`` additionally compares
the window against the immediately preceding window of the same size.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import math
import os
import re
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

__all__ = [
    "TaskRecord",
    "TaskTelemetry",
    "TaskSpan",
    "parse_window",
    "build_report",
    "render_report",
    "main",
    "register",
]

DEFAULT_DB_PATH = Path("metrics/telemetry.sqlite")
ENV_DB_PATH = "SYSTEM_TELEMETRY_DB"
SCHEMA_VERSION = 1


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS task_telemetry (
    row_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id             TEXT    NOT NULL UNIQUE,
    task_type           TEXT    NOT NULL,
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    duration_s          REAL    NOT NULL DEFAULT 0.0,
    tool_calls          INTEGER NOT NULL DEFAULT 0,
    retrieval_calls     INTEGER NOT NULL DEFAULT 0,
    retry_count         INTEGER NOT NULL DEFAULT