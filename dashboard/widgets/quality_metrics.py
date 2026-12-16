# ---- core/metrics.py ----
"""Rolling metrics collector for agent runs and knowledge-base activity.

Counters are appended as newline-delimited JSON to ``data/metrics.jsonl`` so
that the dashboard can rebuild any window (30d trend, 7d growth, etc.) without
losing history on restart.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

METRICS_PATH = Path(os.environ.get("METRICS_PATH", "data/metrics.jsonl"))
LOCK = threading.Lock()

EVENT_RUN = "run"
EVENT_KB_HIT = "kb_hit"
EVENT_KB_ADD = "kb_add"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RunRecord:
    task_type: str
    success: bool
    duration_ms: float
    retries: int = 0
    fallbacks: int = 0
    ts: str = field(default_factory=_now)

    def to_json(self) -> Dict[str, Any]:
        return {
            "kind": EVENT_RUN,
            "ts": self.ts,
            "task_type": self.task_type,
            "success": bool(self.success),
            "duration_ms": float(self.duration_ms),
            "retries": int(self.retries),
            "fallbacks": int(self.fallbacks),
        }


class MetricsCollector:
    """Thread-safe append-only collector of rolling counters."""

    def __init__(self, path: Path | str = METRICS_PATH) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- writes
    def record_run(
        self,
        task_type: str,
        success: bool,
        duration_ms: float,
        retries: int = 0,
        fallbacks: int = 0,
    ) -> None:
        self._append(RunRecord(task_type, success, duration_ms, retries, fallbacks).to_json())

    def record_kb_hit(self, entry_id: str) -> None:
        self._append({"kind": EVENT_KB_HIT, "ts": _now(), "entry_id": entry_id})

    def record_kb_add(self, entry_id: str) -> None:
        self._append({"kind": EVENT_KB_ADD, "ts": _now(), "entry_id": entry_id})

    def _append(self, payload: Dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":"))
        with LOCK:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    # ---------------------------------------------------------------- reads
    def events(self, since: Optional[datetime] = None) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out: List[Dict[str, Any]] = []
        with LOCK:
            with self.path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if since is not None and _parse_ts(ev.get("ts")) < since:
                        continue
                    out.append(ev)
        return out

    def runs(self, days: int = 30) -> List[Dict[str, Any]]:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        return [e for e in self.events(since) if e.get("kind") == EVENT_RUN]

    def kb_events(self, days: int = 30) -> List[Dict[str, Any]]:
        since = datetime.now(timezone.utc) - timedelta(days=days)
        return [e for e in self.events(since) if e.get("kind") in (EVENT_KB_HIT, EVENT_KB_ADD)]


def _parse_ts(ts: Optional[str]) -> datetime:
    if not ts:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


COLLECTOR = MetricsCollector()


# ---- metrics/collector.py ----
"""Per-task quality collector backing the 'System Quality' dashboard widget.

Every completed task appends exactly one JSONL row to ``metrics/tasks.jsonl``
containing latency, token/cost spend, retry+repair counts and knowledge-base
provenance. The dashboard rebuilds four panels from that single stream:

1. p50 / p95 latency per ``task_type``
2. tokens + cost per *successful* task, with a 7-day trend
3. retry / repair count per task (including retries on "successful" tasks)
4. knowledge-base growth curve with hit-rate

Warning badges are raised when ``p95 > 3 * p50`` for a task type or when the
global ``retry_rate`` exceeds 5%.
"""

from __future__ import annotations

import json
import os
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

TASKS_PATH = Path(os.environ.get("TASKS_METRICS_PATH", "metrics/tasks.jsonl"))
LOCK = threading.Lock()

KIND_TASK = "task"
KIND_KB_HIT = "kb_hit"
KIND_KB_ADD = "kb_add"

P95_P95_MULTIPLIER = 3.0
RETRY_RATE_LIMIT = 0.05


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(ts: Optional[str]) -> datetime:
    if not ts:
        return datetime.min.replace(tzinfo=timezone.utc)