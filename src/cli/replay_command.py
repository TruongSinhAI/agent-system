```python
#!/usr/bin/env python3
"""`replay` CLI command.

    replay --task-id <id> [--variant A|B] [--limit 50] [--gate] [--out report.md]

Re-executes a stored task trace inside a sandbox against the *current*
prompt / model / config version and diffs the result against the recorded
baseline:

  * tool sequence (LCS diff: kept / added / removed calls)
  * token count
  * wall time
  * outcome score

Emits a markdown report and, with ``--gate``, exits non-zero when quality
(outcome score) drops more than 5% across the replayed sample.

Exit codes
----------
0   replay completed, gate passed (or not requested)
1   operational error (unknown task, no traces, sandbox failure, ...)
2   gate failure -- quality regression exceeded the 5% threshold
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

QUALITY_DROP_THRESHOLD = 0.05  # 5% relative drop
DEFAULT_LIMIT = 50
VARIANTS = ("A", "B")
GATE_EXIT_CODE = 2
ERROR_EXIT_CODE = 1

TRACE_STORE_ENV = "TRACE_STORE"
TRACE_STORE_DEFAULT = Path("traces")
VERSIONS_FILE = "versions.json"


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ToolCall:
    name: str
    args: Mapping[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return self.name


@dataclass(frozen=True)
class TraceRecord:
    """One recorded execution of a task."""

    trace_id: str
    task_id: str
    variant: str
    recorded_at: str
    version: Mapping[str, str]
    tool_calls: tuple[ToolCall, ...]
    tokens: int
    wall_time_s: float
    outcome_score: float
    status: str = "ok"

    @property
    def sequence(self) -> tuple[str