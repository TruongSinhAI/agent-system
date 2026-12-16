```python
"""Soft-failure detection.

A 100.0% success rate with 0 hard failures over 7 days is as likely to mean
"nothing is being measured" as "nothing is breaking". This module adds four
signals that previously had no metric at all, writes each one as a
`soft_failure` record in the same id space as knowledge entries, and reports
them alongside hard failures in the daily summary.

Signals
  retry_then_success  (a) retry count > 0 on a task that ultimately reported success
  duration_outlier    (b) duration > 3x the trailing 20-task median for that task_type
  tool_call_outlier   (c) tool-call count > 3x the trailing 20-task median for that task_type
  human_correction    (d) any human correction or manual re-run of a completed task

`metrics/blindspots.json` lists which of the four signals have never fired, so a
permanently silent signal is visible as a coverage gap rather than assumed healthy.
"""

from __future__ import annotations

import json
import statistics
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional

TRAILING_WINDOW = 20
DURATION_MULTIPLIER = 3.0
TOOL_CALL_MULTIPLIER = 3.0
MIN_SAMPLES = 5  # below this, a median is not yet meaningful; outlier signals stay quiet
BLINDSPOTS_PATH = Path("metrics/blindspots.json")


# --------------------------------------------------------------------------
# Shared id space
# --------------------------------------------------------------------------

_ID_PREFIXES = {"knowledge": "k", "soft_failure": "s"}


def new_id(kind: str) -> str:
    """Allocate an id from the same space used for knowledge entries.

    Knowledge entries are `k_<ulid>`; soft_failure records are `s_<ulid>` from
    the same allocator, so a soft failure can be referenced by a knowledge
    entry and vice versa without a second id scheme.
    """
    try:
        prefix = _ID_PREFIXES[kind]
    except KeyError:
        raise ValueError(f"unknown id kind: {kind!r}") from None
    return f"{prefix}_{uuid.uuid4().hex}"


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass
class SoftFailure:
    id: str
    signal: str
    task_id: str
    task_type: str
    observed: float
    threshold: float
    median: Optional[float]
    at: float
    evidence: Dict[str, Any] = field(default_factory=dict)
    severity: str = "warn"
    acknowledged: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": "soft_failure",
            "signal": self.signal,
            "task_id": self.task_id,
            "task_type": self.task_type,
            "observed": self.observed,
            "threshold": self.threshold,
            "median": self.median,
            "at": self.at,
            "evidence": self.evidence,
            "severity": self.severity,
            "acknowledged": self.acknowledged,
        }


# --------------------------------------------------------------------------
# Detector
# --------------------------------------------------------------------------


class SoftFailureDetector:
    def __init__(self, store: List[Dict[str, Any]], window: int = TRAILING_WINDOW) -> None:
        self.store = store
        self.window = window
        self._durations: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=window))
        self._tool_calls: Dict[str, Deque[int]] = defaultdict(lambda: deque(maxlen=window))
        self.counts: Dict[str, int] = {s: 0 for s in SIGNALS}
        self.last_fired: Dict[str, Optional[float]] = {s: None for s in SIGNALS}
        self.first_seen: Dict[str, Optional[float]] = {s: None for s in SIGNALS}

    # -- signal (a) --------------------------------------------------------
    def retry_then_success(self, task_id: str, task_type: str, retries: int, at: float) -> Optional[SoftFailure]:
        if retries <= 0:
            return None
        return self._emit(
            "retry_then_success",
            task_id,
            task_type,
            observed=float(retries),
            threshold=0.0,
            median=None,
            at=at,
            evidence={"retries": retries, "final_status": "success"},
        )

    # -- signal (b) --------------------------------------------------------
    def observe_duration(self, task_id: str, task_type: str, duration: float, at: float) -> Optional[SoftFailure]:
        history = self._durations[task_type]
        median = statistics.median(history) if len(history) >= MIN_SAMPLES else None
        hit = None
        if median is not None and median > 0 and duration > DURATION_MULTIPLIER * median:
            hit = self._emit(
                "duration_outlier",
               