```python
"""Near-miss instrumentation for the task runner.

Binary success/failure hides the tasks that *almost* worked.  This module
records the near-miss signals around every task, folds them into a single
0-100 quality score, pushes both the raw signals and the score into the
existing collector stream, and serves them from `metrics --window 7d`.

Signals captured per task
-------------------------
* ``retry_count > 0``
* tool-call errors that were recovered (a failed call followed by a success
  within the same task)
* ``duration > 2x p95`` for that ``task_type``
* token usage ``> 3x median`` for that ``task_type``
* empty or truncated output
* self-reported confidence

Metrics exposed by ``metrics --window 7d``
-----------------------------------------
p50/p95 latency, retry rate, quality-score distribution, and the pre-existing
success rate.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------

DURATION_BREACH_FACTOR = 2.0      # duration > 2x p95 for task_type
TOKEN_BREACH_FACTOR = 3.0         # tokens  > 3x median for task_type
TRUNCATION_TAIL_CHARS = 64        # a tail matching this pattern => truncated
BASELINE_MIN_SAMPLES = 5          # samples needed before a baseline is trusted
BASELINE_TTL_SECONDS = 7 * 24 * 3600

# Quality score weights.  Each near-miss costs points; a clean task scores 100.
SCORE_WEIGHTS = {
    "retry": 12.0,
    "recovered_tool_error": 10.0,
    "slow": 14.0,
    "token_blowout": 10.0,
    "empty_output": 25.0,
    "truncated_output": 18.0,
    "low_confidence": 15.0,
}
LOW_CONFIDENCE_THRESHOLD = 0.6

NEAR_MISS_SIGNALS = tuple(SCORE_WEIGHTS)


# --------------------------------------------------------------------------
# Collector stream
# --------------------------------------------------------------------------


class CollectorStream:
    """Append-only sink shared by every instrumented event.

    The task runner already pushes one record per finished task here; near-miss
    signals and the derived quality score ride along on the same record so no
    second pipeline is needed.
    """

    def __init__(self, sink: Optional[Any] = None) -> None:
        self._sink = sink

    def emit(self, record: Dict[str, Any]) -> None:
        record.setdefault("ts", time.time())
        if self._sink is None:
            return
        write = getattr(self._sink, "write", None)
        if callable(write):
            write(json.dumps(record, sort_keys=True, default=str) + "\n")
        else:
            self._sink(record)


COLLECTOR = CollectorStream()


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Linear-interpolated percentile; ``None`` when there is nothing to read."""
    clean = sorted(v for v in values if v is not None and not math.isnan(v))
    if not clean:
        return None
    if len(clean) == 1:
        return float(clean[0])
    pos = (len(clean) - 1) * q
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(clean[low])
    frac = pos - low
    return float(clean[low] * (1 - frac) + clean[high] * frac)


class Baselines:
    """Per-``task_type`` latency p95 and token median, kept in memory."""

    def __init__(self, ttl: int = BASELINE_TTL_SECONDS) -> None:
        self._durations: Dict[str, Deque[float]] = defaultdict(
            lambda: deque(maxlen=512)
        )
        self._tokens: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=512))
        self._ttl = ttl
        self._seen_at: Dict[str, float] = defaultdict(lambda: 0.0)

    def observe(self, task_type: str, duration: float, tokens: float) -> None:
        self._durations[task_type].append(duration)
        self._tokens[task_type].append(tokens)
        self._seen_at[task_type] = time.time()

    def _fresh(self, task_type: str) -> bool:
        return (time.time() - self._seen_at[task_type]) <= self._ttl

    def p95_latency(self, task_type: str) -> Optional[float]:
        if not self._fresh(task_type) or len(self._durations[task_type]) < BASELINE_MIN_SAMPLES:
            return None
        return percentile(list(self._durations[task_type]), 0.95)

    def median_tokens(self, task_type: str) -> Optional[float]:
        if not self._fresh(task_type) or len(self._tokens[task_type]) < BASELINE_MIN_SAMPLES:
            return None
        return statistics.median(self._tokens[task_type])


BASELINES = Baselines()


# --------------------------------------------------------------------------
# Signal extraction
# --------------------------------------------------------------------------


def _looks_truncated(output: str) -> bool:
    if not output:
        return False
    tail = output[-TRUNCATION_TAIL_CHARS:].rstrip()
    if not tail:
        return False
    markers = ("...", "…", "[truncated", "<truncated", "TRUNCATED")
    if any(m.lower() in tail.lower() for m in markers):
        return True
    # A cut mid-sentence with no terminal punctuation is a strong hint.
    return tail[-1] not in ".!?:\"'`)]}"


def extract_signals(
    *,
    retry_count: int,
    tool_calls: Sequence[Dict[str, Any]],
    duration: float,
    tokens: float,
    output: str,
    confidence: Optional[float],
    task_type: str,
) -> Dict[str, Any]:
    """Turn a finished task into its near-miss signal set."""
    recovered = sum(
        1
        for call in tool_calls
        if call.get("error") and call.get("recovered")
    )
    p95 = BASELINES.p95_latency(task_type)
    median = BASELINES.median_tokens(task_type)

    signals: Dict[str, Any] = {
        "retry_count": int(retry_count),
        "recovered_tool_errors": int(recovered),
        "duration": float(duration),
        "tokens": float(tokens),
        "duration_p95_baseline": p95,
        "token_median_baseline": median,
        "empty_output": not bool(output and output.strip()),
        "truncated_output": _looks_truncated(output or ""),
        "confidence": confidence,
    }

    flags = {
        "retry": int(retry_count) > 0,
        "recovered_tool_error": recovered > 0,
        "slow": p95 is not None and duration > DURATION_BREACH_FACTOR * p95,
        "token_blowout": median is not None and tokens > TOKEN_BREACH_FACTOR * median,
        "empty_output": signals["empty_output"],
        "truncated_output": signals["truncated_output"],
        "low_confidence": (
            confidence is not None and confidence < LOW_CONFIDENCE_THRESHOLD
        ),
    }
    signals["flags"] = flags
    signals["near_miss"] = any(flags.values())
    return signals


def quality_score(signals: Dict[str, Any]) -> float:
    """0-100 score; 100 means the task landed clean