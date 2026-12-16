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

Success extraction
------------------
In addition to the batch mining above, a distilled entry is written after
*every* successful task by the task-completion hook in
``src/core/executor.py``::

    from knowledge.success_mining import on_task_success
    ...
    on_task_success(record)          # fire-and-forget, never raises

Each distilled entry carries ``task_signature``, ``approach_taken``,
``tools_used``, ``token_cost``, ``latency_ms`` and ``reusable_pattern``.
Knowledge therefore accrues from successes, not only failures.  At most
one entry is kept per unique ``task_signature``; when a signature repeats,
the three highest-scoring variants are retained.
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
EXTRACTED_PATH = KNOWLEDGE_DIR / "extracted.jsonl"
STATE_PATH = KNOWLEDGE_DIR / ".success_mining_state.json"

MIN_REPEAT = 3          # a pattern must repeat >= 3 times to be a candidate
BATCH_SIZE = 100        # run the job on every 100th completed task
P95_QUANTILE = 0.95
CONFIDENCE_FLOOR = 0.55

MAX_VARIANTS_PER_SIGNATURE = 3   # top-3 scoring variants kept per signature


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
