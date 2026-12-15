```python
"""Metrics layer for task execution telemetry.

Records one JSON line per task to ``metrics/tasks.jsonl`` and maintains a
rolling daily summary at ``metrics/summary_<date>.json`` containing p50/p95
duration, mean tokens, mean tool calls, retry rate and a per-task-type
breakdown.  ``report(window='7d')`` prints a today-vs-prior-window
comparison table and flags any metric that regressed by more than 20%.
"""

from __future__ import annotations

import json
import os
import statistics
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

METRICS_DIR = Path(os.environ.get("METRICS_DIR", "metrics"))
TASKS_FILE = METRICS_DIR / "tasks.jsonl"
SUMMARY_GLOB = "summary_*.json"

REGRESSION_THRESHOLD = 0.20  # >20% worse than the baseline is a regression

# Metrics where a larger value is worse.  Everything else is "higher is better".
_HIGHER_IS_WORSE = {
    "p50_duration_ms",
    "p95_duration_ms",
    "mean_tokens",
    "mean_tool_calls",
    "retry_rate",
}


# --------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------
@dataclass
class TaskMetric:
    """A single task's execution metrics."""

    task_id: str
    ts: str
    status: str  # "ok" | "error" | "timeout" | "cancelled"
    duration_ms: float
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    retries: int = 0
    kb_entry_ids_used: List[str] = field(default_factory=list)
    error_class: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.ts:
            self.ts = _now_iso()
        self.kb_entry_ids_used = list(self.kb_entry_ids_used or [])

    # -- serialisation ----------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "TaskMetric":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in raw.items() if k in known})

    @classmethod
    def from_json(cls, line: str) -> "TaskMetric":
        return cls.from_dict(json.loads(line))

    # -- derived ----------------------------------------------------------
    @property
    def dt(self) -> datetime:
        return _parse_ts(self.ts)

    @property
    def date(self) -> date:
        return self.dt.date()

    @property
    def total_tokens(self) -> int:
        return int(self.tokens_in) + int(self.tokens_out)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def task_type(self) -> str:
        """Task type is the leading alpha segment of the task id.

        ``"retrieve-8f21"`` -> ``"retrieve"``, ``"synth_42"`` -> ``"synth"``.
        Falls back to ``"unknown"``.
        """
        head = str(self.task_id).split("-", 1)[0].split("_", 1)[0].strip()
        return head.lower() or "unknown"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_ts(ts: str) -> datetime:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------
# Append-only log
# --------------------------------------------------------------------------
def append_metric(metric: TaskMetric, path: Path = TASKS_FILE) -> Path:
    """Write one JSON line for ``metric`` to the tasks log."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(metric.to_dict(), separators=(",", ":")) + "\n")
    return path


def record(
    task_id: str,
    status: str,
    duration_ms: float,
    *,
    tokens_in: int = 0,
    tokens_out: int = 0,
    tool_calls: int = 0,
    retries: int = 0,
    kb_entry_ids_used: Optional[Sequence[str]] = None,
    error_class: Optional[str] = None,
    ts: Optional[str] = None,
) -> TaskMetric:
    """Build a :class:`TaskMetric`, append it, and return it."""
    metric = TaskMetric(
        task_id=task_id,
        ts=ts or _now_iso(),
        status=status,
        duration_ms=float(duration_ms),
        tokens_in=int(tokens_in),
        tokens_out=int(tokens_out),
        tool_calls=int(tool_calls),
        retries=int(retries),
        kb_entry_ids_used=list(kb_entry_ids_used or []),
        error_class=error_class,
    )
    append_metric(metric)
    return metric


def iter_metrics(path: Path = TASKS_FILE) -> Iterable[TaskMetric]:
    """Yield every well-formed metric in the log, oldest first."""
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield TaskMetric.from_json(line)
            except (json.JSONDecodeError, TypeError):
                continue


def load_metrics(
    since: Optional[datetime] = None, until: Optional[datetime] = None
) -> List[TaskMetric]:
    out = []
    for m in iter_metrics():
        if since is not None and m.dt < since:
            continue
        if until is not None and m.dt >= until:
            continue
        out.append(m)
    return out


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------
def percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolation percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    data = sorted(float(v) for v in values)
    if len(data) == 1:
        return data[0]
    pos = (len(data) - 1) * (pct / 10