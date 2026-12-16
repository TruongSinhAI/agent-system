"""Quality scoring for task runs.

Emits a 0-100 score per task from four weighted signals:
  (a) retry_count      - 0 retries = full points
  (b) latency          - vs. per-task-type p50 baseline (telemetry/baselines.json)
  (c) token efficiency - output_length vs. same-type median
  (d) tool_calls       - vs. same-type median

Writes one JSONL row per task to telemetry/scores.jsonl and exposes a CLI:

    python -m quality_scorer scores report --window 7d
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

TELEMETRY_DIR = Path(os.environ.get("TELEMETRY_DIR", "telemetry"))
BASELINES_PATH = TELEMETRY_DIR / "baselines.json"
SCORES_PATH = TELEMETRY_DIR / "scores.jsonl"

WEIGHTS = {
    "retries": 0.30,
    "latency": 0.30,
    "tokens": 0.20,
    "tool_calls": 0.20,
}

MAX_RETRIES_FOR_PENALTY = 3
WINDOW_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


@dataclass
class TaskResult:
    task_id: str
    task_type: str
    retries: int = 0
    latency_ms: float = 0.0
    tokens: int = 0
    tool_calls: int = 0
    ts: float = field(default_factory=lambda: time.time())


def _ratio_score(actual: float, baseline: float) -> float:
    """100 when actual <= baseline, decaying to 0 at 3x baseline."""
    if baseline <= 0:
        return 100.0
    ratio = actual / baseline
    if ratio <= 1.0:
        return 100.0
    return max(0.0, 100.0 * (1.0 - (ratio - 1.0) / 2.0))


def _retry_score(retries: int) -> float:
    if retries <= 0:
        return 100.0
    return max(0.0, 100.0 * (1.0 - retries / MAX_RETRIES_FOR_PENALTY))


class BaselineStore:
    """Per-task-type p50 latency, median tokens, median tool_calls."""

    def __init__(self, path: Path = BASELINES_PATH):
        self.path = path
        self._data: Dict[str, Dict[str, float]] = {}
        if path.exists():
            self._data = json.loads(path.read_text())

    def get(self, task_type: str) -> Dict[str, float]:
        return self._data.get(task_type, {})

    def p50_latency(self, task_type: str) -> float:
        return float(self.get(task_type).get("p50_latency_ms", 0.0))

    def median_tokens(self, task_type: str) -> float:
        return float(self.get(task_type).get("median_tokens", 0.0))

    def median_tool_calls(self, task_type: str) -> float:
        return float(self.get(task_type).get("median_tool_calls", 0.0))

    def update(self, task_type: str, latency_ms: float, tokens: int, tool_calls: int) -> None:
        entry = self._data.setdefault(task_type, {})
        latencies = list(entry.get("latency_samples", [])) + [latency_ms]
        tok = list(entry.get("token_samples", [])) + [tokens]
        tc = list(entry.get("tool_call_samples", [])) + [tool_calls]
        entry["latency_samples"] = latencies[-1000:]
        entry["token_samples"] = tok[-1000:]
        entry["tool_call_samples"] = tc[-1000:]
        entry["p50_latency_ms"] = statistics.median(latencies)
        entry["median_tokens"] = statistics.median(tok)
        entry["median_tool_calls"] = statistics.median(tc)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2, sort_keys=True))


class QualityScorer:
    def __init__(self, baselines: Optional[BaselineStore] = None, scores_path: Path = SCORES_PATH):
        self.baselines = baselines or BaselineStore()
        self.scores_path = scores_path

    def score(self, result: TaskResult) -> Dict[str, object]:
        b = self.baselines.get(result.task_type)
        s_retries = _retry_score(result.retries)
        s_latency = _ratio_score(result.latency_ms, self.baselines.p50_latency(result.task_type))
        s_tokens = _ratio_score(result.tokens, self.baselines.median_tokens(result.task_type))
        s_tools = _ratio_score(result.tool_calls, self.baselines.median_tool_calls(result.task_type))

        total = (
            WEIGHTS["retries"] * s_retries
            + WEIGHTS["latency"] * s_latency
            + WEIGHTS["tokens"] * s_tokens
            + WEIGHTS["tool_calls"] * s_tools
        )
        score = round(max(0.0, min(100.0, total)), 2)

        row = {
            "ts": result.ts,
            "task_id": result.task_id,
            "task_type": result.task_type,
            "score": score,
            "retries": result.retries,
            "latency_ms": result.latency_ms,
            "tokens": result.tokens,
            "tool_calls": result.tool_calls,
            "signals": {
                "retries": round(s_retries, 2),
                "latency": round(s_latency, 2),
                "tokens": round(s_tokens, 2),
                "tool_calls": round(s_tools, 2),
            },
            "baseline": {
                "p50_latency_ms": self.baselines.p50_latency(result.task_type),
                "median_tokens": self.baselines.median_tokens(result.task_type),
                "median_tool_calls": self.baselines.median_tool_calls(result.task_type),
            },
        }
        self._append(row)
        return row

    def record(self, result: TaskResult) -> Dict[str, object]:
        row = self.score(result)
        self.baselines.update(
            result.task_type, result.latency_ms, result.tokens, result.tool_calls
        )
        self.baselines.save()
        return row

    def _append(self, row: Dict[str, object]) -> None:
        self.scores_path.parent.mkdir(parents=True, exist_ok=True)
        with self.scores_path.open("a") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def _parse_window(spec: str) -> timedelta:
    spec = spec.strip().lower()
    if not spec:
        return timedelta(days=7)
    unit = spec[-1]
    if unit not in WINDOW_UNITS:
        raise ValueError(f"unknown window unit in {spec!r}")
    try:
        n = float(spec[:-1])
    except ValueError:
        n = 1.0
    return timedelta(seconds=n * WINDOW_UNITS[unit])


def _load_rows(path: Path, since: float) -> List[Dict]:
    if not path.exists():
        return []
    rows = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if float(row.get("ts", 0)) >= since:
                rows.append(row)
    return rows


def _pct(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    k = (len(s) - 1) * pct / 100.0
    lo