"""kb — knowledge-base CLI with per-task telemetry capture and drift detection.

Telemetry
---------
Every task run records: tokens_in, tokens_out, latency_ms, tool_call_count and
the KB entries that were injected into the prompt.  Raw events are appended to
``metrics/telemetry.jsonl`` and aggregated into ``metrics/daily_rollup.json``,
keyed by date and then by task_type.

Drift
-----
``kb drift`` compares today's rollup against the trailing 7-day mean and flags
any task_type whose mean latency rose by more than 25% or whose token cost rose
by more than 30%, printing the top 5 regressed types together with the KB
entries responsible for the regression.

Usage
-----
    kb record --task-type summarize --tokens-in 1200 --tokens-out 340 \
              --latency-ms 4210 --tool-calls 3 --kb-entries kb://a,kb://b
    kb rollup
    kb drift [--top 5] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

METRICS_DIR = Path(os.environ.get("KB_METRICS_DIR", "metrics"))
RAW_LOG = METRICS_DIR / "telemetry.jsonl"
ROLLUP = METRICS_DIR / "daily_rollup.json"

# Token cost model: output tokens are the expensive half of a response.
TOKEN_COST_WEIGHTS = {"in": 1.0, "out": 4.0}

DRIFT_LOOKBACK_DAYS = 7
LATENCY_DRIFT_THRESHOLD = 0.25
TOKEN_COST_DRIFT_THRESHOLD = 0.30
DEFAULT_TOP_N = 5


# --------------------------------------------------------------------------- #
# Telemetry record
# --------------------------------------------------------------------------- #
@dataclass
class TelemetryEvent:
    task_type: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    tool_call_count: int
    kb_entries_injected: list[str] = field(default_factory=list)
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def day(self) -> str:
        return self.ts[:10]

    @property
    def token_cost(self) -> float:
        return (
            self.tokens_in * TOKEN_COST_WEIGHTS["in"]
            + self.tokens_out * TOKEN_COST_WEIGHTS["out"]
        )


def append_raw(event: TelemetryEvent) -> None:
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    with RAW_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(event), sort_keys=True) + "\n")


def iter_raw() -> Iterator[TelemetryEvent]:
    if not RAW_LOG.exists():
        return
    with RAW_LOG.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield TelemetryEvent(**json.loads(line))
            except TypeError:
                continue


# --------------------------------------------------------------------------- #
# Daily rollup
# --------------------------------------------------------------------------- #
def _empty_bucket() -> dict:
    return {
        "runs": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "latency_ms_sum": 0,
        "latency_ms_mean": 0.0,
        "tool_call_count": 0,
        "tool_call_count_mean": 0.0,
        "token_cost": 0.0,
        "token_cost_mean": 0.0,
        "kb_entries": Counter(),
    }


def _merge(bucket: dict, event: TelemetryEvent) -> None:
    bucket["runs"] += 1
    bucket["tokens_in"] += event.tokens_in
    bucket["tokens_out"] += event.tokens_out
    bucket["latency_ms_sum"] += event.latency_ms
    bucket["tool_call_count"] += event.tool_call_count
    bucket["token_cost"] += event.token_cost
    bucket["kb_entries"].update(event.kb_entries_injected)


def _finalize(bucket: dict) -> dict:
    runs = max(bucket["runs"], 1)
    return {
        "runs": bucket["runs"],
        "tokens_in": bucket["tokens_in"],
        "tokens_out": bucket["tokens_out"],
        "latency_ms_sum": bucket["latency_ms_sum"],
        "latency_ms_mean": round(bucket["latency_ms_sum"] / runs, 2),
        "tool_call_count": bucket["tool_call_count"],
        "tool_call_count_mean": round(bucket["tool_call_count"] / runs, 2),
        "token_cost": round(bucket["token_cost"], 2),
        "token_cost_mean": round(bucket["token_cost"] / runs, 2),
        "kb_entries": dict(bucket["kb_entries"].most_common()),
    }


def load_rollup() -> dict:
    if not ROLLUP.exists():
        return {}
    try:
        return json.loads(ROLLUP.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_rollup(rollup: dict) -> None:
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ROLLUP.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rollup, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(ROLLUP)


def update_rollup(events: Iterable[TelemetryEvent]) -> dict:
    rollup = load_rollup()
    for event in events:
        day = rollup.setdefault(event.day, {})
        bucket = day.get(event.task_type) or _empty_bucket()
        _merge(bucket, event)
        day[event.task_type] = _finalize(bucket)
    save_rollup(rollup)
    return rollup


def rebuild_rollup() -> dict:
    rollup: dict[str, dict[str, dict]] = defaultdict(dict)
    for event in iter_raw():
        day = rollup.setdefault(event.day, {})
        bucket = day.get(event.task_type) or _empty_bucket()
        _merge(bucket, event)
        day[event.task_type] = _finalize(bucket)
    save_rollup(dict(rollup))
    return dict(rollup)


# --------------------------------------------------------------------------- #
# Drift detection
# --------------------------------------------------------------------------- #
@dataclass
class DriftFlag:
    task_type: str
    latency_today: float
    latency_baseline: float
    latency_delta: float
    token_cost_today: float
    token_cost_baseline: float
    token_cost_delta: float
    reasons: list[str]
    responsible_entries: list[tuple[str, int, float]]

    @property
    def severity(self) -> float:
        return max(self.latency_delta, self.token_cost_delta)


def _baseline(rollup