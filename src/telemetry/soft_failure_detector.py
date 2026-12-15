"""Near-miss ("soft failure") detection for the kb task telemetry pipeline.

A task can report ``status == "success"`` and still have been a poor outcome.
This module runs as a *post-task hook*: it inspects every completed task
record, compares it against rolling statistics for its own task type, and
writes flagged records to ``data/telemetry/soft_failures.jsonl`` with a
composite ``near_miss_score``.

Flagged conditions (any one is enough to flag):

* ``DURATION_P95``        duration > 2x rolling p95 for the task type
* ``RETRY_THEN_SUCCESS``  retry_count > 0 despite final success
* ``OUTPUT_TRUNCATED``    output was truncated by a limit
* ``SCHEMA_COERCED``      output required schema coercion to validate
* ``TOOL_CALL_BURST``     tool_call_count > 1.5x rolling median for the type
* ``FALLBACK_PATH``       a fallback/degraded path was taken

The companion CLI command ``kb review --near-misses`` surfaces the top 20
by score for human/LLM triage into knowledge entries.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "SCHEMA_VERSION",
    "SOFT_FAILURES_PATH",
    "TASK_LOG_PATH",
    "NearMissThresholds",
    "Finding",
    "TaskRecord",
    "RollingStats",
    "detect_near_misses",
    "score_findings",
    "NearMissDetector",
    "near_miss_post_task_hook",
    "review_near_misses",
    "triage_packet",
    "add_review_arguments",
    "handle_review",
    "main",
]

SCHEMA_VERSION = "near_miss.v1"

TASK_LOG_PATH = Path(os.environ.get("KB_TASK_LOG", "data/telemetry/tasks.jsonl"))
SOFT_FAILURES_PATH = Path(
    os.environ.get("KB_SOFT_FAILURES", "data/telemetry/soft_failures.jsonl")
)

DEFAULT_REVIEW_LIMIT = 20


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NearMissThreshold