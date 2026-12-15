```python
"""kb.digest — daily task-trace digest and automation candidate mining.

Pipeline
--------
1. Load the day's task traces.
2. Cluster traces into recurring task classes (tool-sequence signature +
   parameter shape), keeping the highest-frequency member of each class as
   the "winning cluster template".
3. Rank the top N (default 5) classes by frequency and compute for each:
   occurrence count, median latency, median token cost, parameter variance.
4. Flag classes that are >=10 occurrences/day, have parameter variance below
   a threshold, and a 100% success rate as ``automation_candidate``.
5. Emit a concrete proposal per candidate: suggested schedule (cron derived
   from the occurrence hour histogram), suggested tool sequence (from the
   winning cluster template), and estimated daily cost savings.
6. Render a dashboard widget named ``automation_candidates`` plus a markdown
   digest at ``reports/digest-YYYY-MM-DD.md``.
7. Expose identical data through ``kb stats --automation``.
8. Track adoption: log when a proposed candidate is actually scheduled.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "top_n": 5,
    "min_occurrences_per_day": 10,
    "max_param_variance": 0.05,
    "required_success_rate": 1.0,
    "token_price_per_1k": 0.004,
    "latency_cost_per_second": 0.0002,
    "schedule_overhead_cost": 0.05,
    "traces_dir": "traces",
    "reports_dir": "reports",
    "adoption_log": "reports/adoptions.jsonl",
    "scheduler_manifest": "scheduler/jobs.json",
}


@dataclass
class DigestConfig:
    top_n: int = DEFAULT_CONFIG["top_n"]
    min_occurrences_per_day: int = DEFAULT_CONFIG["min_occurrences_per_day"]
    max_param_variance: float = DEFAULT_CONFIG["max_param_variance"]
    required_success_rate: float = DEFAULT_CONFIG["required_success_rate"]
    token_price_per_1k: float = DEFAULT_CONFIG["token_price_per_1k"]
    latency_cost_per_second: float = DEFAULT_CONFIG["latency_cost_per_second"]
    schedule_overhead_cost: float = DEFAULT_CONFIG["schedule_overhead_cost"]
    traces_dir: Path = Path(DEFAULT_CONFIG["traces_dir"])
    reports_dir: Path = Path(DEFAULT_CONFIG["reports_dir"])
    adoption_log: Path = Path(DEFAULT_CONFIG["adoption_log"])
    scheduler_manifest: Path = Path(DEFAULT_CONFIG["scheduler_manifest"])

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DigestConfig":
        cfg = cls()
        for key, value in raw.items():
            if not hasattr(cfg, key):
                continue
            current = getattr(cfg, key)
            setattr(cfg, key, Path(value) if isinstance(current, Path) else value)
        return cfg


# --------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------


@dataclass
class TaskTrace:
    trace_id: str
    ts: datetime
    tool_sequence: list[str]
    params: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    token_cost: int = 0
    success: bool = True

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "TaskTrace":
        ts = raw.get("ts") or raw.get("timestamp")
        if isinstance(ts, str):
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        elif isinstance(ts, (int, float)):
            ts = datetime.fromtimestamp(ts, tz=timezone.utc)
        elif not isinstance(ts, datetime):
            ts = datetime.now(tz=timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return cls(
            trace_id=str(raw.get("trace_id") or raw.get("id") or ""),
            ts=ts.astimezone(timezone.utc),
            tool_sequence=[str(t) for t in raw.get("tools", raw.get("tool_sequence", []))],
            params=dict(raw.get("params", {}) or {}),
            latency_ms=float(raw.get("latency_ms", 0.0)),
            token_cost=int(raw.get("token_cost", 0)),
            success=bool(raw.get("success", True)),
        )


@dataclass
class TaskClass:
    name: str
    signature: str
    occurrences: int
    median_latency_ms: float
    median_token_cost: float
    param_variance: float
    success_rate: float
    hour_histogram: dict[int, int]
    template: list[str]
    traces: list[TaskTrace]


@dataclass
class AutomationCandidate:
    task_class: str
    occurrences: int
    median_latency_ms: float
    median_token_cost: float
    param_variance: float
    success_rate: float
    suggested_schedule: str
    suggested_tool_sequence: list[str]
    estimated_daily_savings: float
    reasons: list[str]


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def load_traces(day: date, cfg: DigestConfig) -> list[TaskTrace]:
    traces: list[TaskTrace] = []
    root = cfg.traces_dir
    candidates = [
        root / f"{day.isoformat()}.jsonl",
        root / f"{day.isoformat()}.json",
        root / "traces.jsonl",
    ]
    for path in candidates:
        if path.is_file():
            traces.extend(_read_trace_file(path))
            if path.name != "traces.jsonl":
                break
    return [t for t in traces if t.ts.date() == day]


def _read_trace_file(path: Path) -> Iterable[TaskTrace]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if path.suffix == ".json":
        data = json.loads(text)
        records = data if isinstance(data, list) else data.get("traces", [])
    else:
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
    return [TaskTrace.parse(r) for r in records]


# --------------------------------------------------------------------------