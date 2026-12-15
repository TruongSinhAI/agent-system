"""kb/quality.py — continuous quality scoring for successful tasks.

Binary success/failure is saturated at 100%, so it carries no signal about
*how well* a task ran.  This module adds a graded `quality` score in [0, 1]
computed from four sub-signals, exposes it through the `kb quality` CLI
command, and wires the same scorer into the task wrapper so every result
persists a `quality` field to the telemetry log.

Score definition
----------------
    quality = 0.4 * normalized_latency
            + 0.3 * token_efficiency
            + 0.2 * step_count_efficiency
            + 0.1 * retry_penalty

where, for a task of `task_type` with baseline medians derived from the
telemetry log:

    normalized_latency      = p50_latency / max(latency, p50_latency)
    token_efficiency        = median_tokens / max(tokens_used, median_tokens)
    step_count_efficiency   = median_steps  / max(steps, median_steps)
    retry_penalty           = 1 / (1 + retries)

Each term is 1.0 at (or better than) the per-task-type baseline and decays
monotonically as the metric worsens, so no term saturates at the top and the
composite never collapses to a constant.

Baselines are per task type because latency, token and step budgets differ
by an order of magnitude between, e.g., `summarize` and `refactor-repo`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

WEIGHTS: Dict[str, float] = {
    "latency": 0.40,
    "tokens": 0.30,
    "steps": 0.20,
    "retries": 0.10,
}

DEFAULT_TELEMETRY_PATH = Path(
    os.environ.get("KB_TELEMETRY", str(Path.home() / ".kb" / "telemetry.jsonl"))
)

# Fallback baselines used when a task type has too few samples in the window.
DEFAULT_BASELINE = {
    "p50_latency_s": 30.0,
    "median_tokens": 4_000,
    "median_steps": 8,
}

MIN_BASELINE_SAMPLES = 5

# --------------------------------------------------------------------------- #
# Telemetry access
# --------------------------------------------------------------------------- #


def telemetry_path() -> Path:
    return Path(os.environ.get("KB_TELEMETRY", str(DEFAULT_TELEMETRY_PATH)))


def read_telemetry(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Read the JSONL telemetry log, skipping malformed lines."""
    path = Path(path) if path else telemetry_path()
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def append_telemetry(record: Mapping[str, Any], path: Optional[Path] = None) -> None:
    """Append one record to the telemetry log, creating it if needed."""
    path = Path(path) if path else telemetry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")


_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str) -> timedelta:
    """Parse a human window such as '24h', '30m', '7d' or '45s'."""
    match = _DURATION_RE.match(text or "")
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid duration {text!r}; expected e.g. 30m, 24h, 7d"
        )
    value, unit = float(match.group(1)), match.group(2).lower()
    return timedelta(seconds=value * _UNIT_SECONDS[unit])


def since_iso(window: timedelta) -> str:
    return (datetime.now(timezone.utc) - window).isoformat()


# --------------------------------------------------------------------------- #
# Baselines
# --------------------------------------------------------------------------- #


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _p50(values: Sequence[float]) -> float:
    return _median(values)


@dataclass(frozen=True)
class Baseline:
    task_type: str
    p50_latency_s: float
    median_tokens: float
    median_steps: float
    samples: int

    @property
    def is_fallback(self) -> bool:
        return self.samples < MIN_BASELINE_SAMPLES


def build_baselines(
    rows: Iterable[Mapping[str, Any]], task_types: Optional[Iterable[str]] = None
) -> Dict[str, Baseline]:
    """Compute per-task-type latency/tokens/steps medians from telemetry."""
    buckets: Dict[str, Dict[str, List[float]]] = {}