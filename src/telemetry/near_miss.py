near_miss.py — Soft-failure ("near-miss") detection for task telemetry.

Motivation
----------
A binary success/failure metric hides degradation: a run that succeeds on the
fourth retry, takes 6x the normal latency, burns 3x the tokens, or returns an
empty-but-successful payload all count as "success".  Over time the reported
success rate stays pinned at 100% while the system quietly rots.

This module adds four *independent* near-miss signals, emits one verdict per
run to ``metrics/near_misses.jsonl``, and exposes the aggregates needed by the
"Silent Degradation" dashboard widget.

Signals
-------
1. ``retry``            retry_count > 0 even though the run finally succeeded.
2. ``latency``          wall-clock latency > p95 of the trailing 7-day window
                        for the same ``task_type``.
3. ``spend``            token/cost spend > 1.5x the trailing 7-day median.
4. ``validation``       output validation warnings present, or the result was
                        empty while still marked successful.

A run is a near miss when at least one signal fires (``NEAR_MISS_MIN_SIGNALS``
is configurable).  Signals are reported independently so that a single
degradation mode cannot mask another.

Telemetry hook
--------------
Callers that observe degradation directly (rather than through a scored run)
use ``record_near_miss(task_id, kind, detail)``.  It fires for:

* ``retry``      — retry_count > 0 on a run that ultimately succeeded,
* ``warn_log``   — any WARN-level log line emitted during the task,
* ``fallback``   — a fallback code path was taken,
* ``slow``       — duration > 2x the rolling p50 for that ``task_type``,
* ``validation`` — output validation warning.

Every hook fires an append-only line to ``telemetry/near_misses.jsonl``.
``near-miss report --window 7d`` reads that file back and groups the counts by
``kind`` and by ``task_type``.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "NearMissVerdict",
    "NearMissSignal",
    "NearMissKind",
    "score_run",
    "NearMissRecorder",
    "TrailingBaseline",
    "compute_health",
    "build_health_router",
    "silent_degradation_widget",
    "record_near_miss",
    "near_miss_report