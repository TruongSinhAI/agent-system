```python
#!/usr/bin/env python3
"""success_mining.py — nightly / every-100th-task success mining job.

Records per-task telemetry, groups by task_type, and emits candidate
knowledge entries when a pattern repeats >= 3 times.  Candidates are
appended to ``knowledge/candidates.jsonl`` and must be promoted with::

    kb promote <id>

Scheduling
----------
* nightly cron  — 02:15 local  (``0 15 2 * * *``)
* event hook    — fired on every 100th completed task (counter in state)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

REPO_ROOT = Path(os.environ.get("KB_REPO_ROOT", Path.cwd()))
KNOWLEDGE_DIR = REPO_ROOT / "knowledge"
CANDIDATES_PATH = KNOWLEDGE_DIR / "candidates.jsonl"
EVENTS_PATH = KNOWLEDGE_DIR / "task_events.jsonl"
STATE_PATH = KNOWLEDGE_DIR / ".success_mining_state.json"

MIN_REPEAT = 3          # a pattern must repeat >= 3 times to be a candidate
BATCH_SIZE = 100        # run the job on every 100th completed task
P95_QUANTILE = 0.95
CONFIDENCE_FLOOR = 0.55


# --------------------------------------------------------------------------
# telemetry record
# --------------------------------------------------------------------------

@dataclass
class TaskRecord:
    """One completed task, as recorded by the success-mining job."""

    task_id: str
    task_type: str
    prompt_hash: str
    tools_called: List[str]
    retry_count: int
    duration_s: float
    token_cost: int
    output_checksum: str
    started_at: str
    finished_at: str

    @staticmethod
    def hash_prompt(prompt: str) -> str:
        return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def checksum_output(output: str) -> str:
        return hashlib.sha256(output.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def build(
        cls,
        *,
        task_id: str,
        task_type: str,
        prompt: str,
        tools_called: Sequence[str],
        retry_count: int,
        duration_s: float,
        token_cost: int,
        output: str,
    ) -> "TaskRecord":
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return cls(
            task_id=task_id,
            task_type=task_type,
            prompt_hash=cls.hash_prompt(prompt),
            tools_called=list(tools_called),
            retry_count=int(retry_count),
            duration_s=float(duration_s),
            token_cost=int(token_cost),
            output_checksum=cls.checksum_output(output),
            started_at=now,
            finished_at=now,
        )


# --------------------------------------------------------------------------
# event log
# --------------------------------------------------------------------------

def append_event(record: TaskRecord) -> None:
    KNOWLEDGE_DIR.mkdir(parents=True, exist_ok=True)
    with EVENTS_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(record), sort_keys=True) + "\n")


def read_events() -> List[Dict[str, Any]]:
    if not EVENTS_PATH.exists():
        return []
    events = []
    with EVENTS_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


# --------------------------------------------------------------------------
# pattern mining
# --------------------------------------------------------------------------

def _p95(values: Iterable[float]) -> float:
    vals = sorted(values)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return vals[0]
    idx = min(len(vals) - 1, int(round(P95_QUANTILE * (len(vals) - 1))))
    return vals[idx]


def tool_sequence(tools: Sequence[str]) -> str:
    """Collapse a call list to the ordered, de-duplicated tool sequence."""
    out: List[str] = []
    for t in tools:
        if not out or out[-1] != t:
            out.append(t)
    return " -> ".join(out) if out else "(none)"


def _confidence(n: int, purity: float, stability: float) -> float:
    """Blend repetition count, pattern purity and metric stability."""
    count_factor = min(1.0, n / 10.0)
    return round(0.5 * count_factor + 0.3 * purity + 0.2 * stability, 3)


def mine(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Group events by task_type and emit candidate knowledge entries."""
    by_type: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events:
        by_type.setdefault(ev.get("task_type", "unknown"), []).append(ev)

    candidates: List[Dict[str, Any]] = []

    for task_type, rows in sorted(by_type.items()):
        if len(rows) < MIN_REPEAT:
            continue

        # --- tool-sequence pattern -------------------------------------
        seq_counts: Dict[str, int] = {}
        for r in rows:
            seq_counts[tool_sequence(r.get("tools_called", []))] = (
                seq_counts.get(tool_sequence(r.get("tools_called", [])), 0) + 1
            )
        for seq, n in sorted(seq_counts.items(), key=lambda kv: -kv[1]):
            if n < MIN_REPEAT:
                continue
            purity = n / len(rows)
            candidates.append(
                {
                    "kind": "tool_sequence",
                    "task_type": task_type,
                    "claim": (
                        f"{n} tasks of type '{task_type}' consistently use "
                        f"tool sequence: {seq}"
                    ),
                    "evidence": {"n": n, "of": len(rows), "sequence": seq},
                    "confidence": _confidence(n, purity, 1.0 - (1.0 - purity) / 2),
                }
            )

        # --- duration pattern ------------------------------------------
        durations = [float(r.get("duration_s", 0.0)) for r in rows]
        p95 = _p95(durations)
        mean = statistics.fmean(durations) if durations else 0.0
        spread = (p95 - mean) / p95 if p95 else 0.0
        candidates.append(
            {
                "kind": "duration_p95",
                "task_type": task_type,
                "claim": (
                    f"p95 duration for type '{task_type}' is {p95:.1f}s "
                    f"(mean {mean:.1f}s over {len(rows)} tasks)"
                ),
                "evidence": {
                    "n": len(rows),
                    "p95_s": round(p95, 3),
                    "mean_s": round(mean, 3),
                },
                "confidence": _confidence(len(rows), 1.0, max(0.0, 1.0 - spread)),
            }
        )

        # --- retry pattern ---------------------------------------------
        retries = [int(r.get("retry_count", 0)) for r in rows]
        if statistics.fmean(retries) >= 1.0:
            candidates.append(
                {
                    "kind": "retry_heavy",
                    "task_type": task_type,
                    "claim": (
                        f"type '{task_type}' retries on average "
                        f"{statistics.fmean(retries):.1f}x across {len(rows)} tasks"
                    ),
                    "evidence": {
                        "n": len(rows),
                        "mean_retries": round(statistics.fmean(retries), 3),
                    },
                    "confidence": _confidence(len(rows), 0.8, 0.8),
                }
            )

        # ---