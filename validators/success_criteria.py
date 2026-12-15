```python
"""
Independent verification layer for agent task execution.

Replaces trust in self-reported success with post-hoc verification.

Adds:
  - verify(task, result) hook executed after every task
  - (a) non-empty output check
  - (b) schema / parse check for structured outputs
  - (c) tool-level check: every invoked tool must return a non-error status
  - (d) optional assertion callbacks registered per task type
  - tasks that self-report success but fail verify() are logged with
    status='silent_failure' and counted separately from normal failures
  - alerts raised when silent_failure_rate > 2%

Drop-in usage:

    from verification import Verifier, Task, TaskResult, ToolInvocation

    verifier = Verifier(alert_threshold=0.02)

    verifier.register_assertions(
        "web_search",
        lambda task, result: None if "error" not in str(result.output).lower()
                                else "output contains an error marker",
    )

    result = agent.run(task)
    outcome = verifier.verify(task, result)

    if outcome.is_silent_failure:
        log.warning("silent failure on task %s", task.id)

    if verifier.silent_failure_rate > verifier.alert_threshold:
        verifier.fire_alert()
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Statuses
# ---------------------------------------------------------------------------

STATUS_SUCCESS = "success"
STATUS_FAILURE = "failure"
STATUS_SILENT_FAILURE = "silent_failure"

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class ToolInvocation:
    """A single tool call made while executing a task."""

    name: str
    status: str = "ok"          # any non-error status accepted
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_error(self) -> bool:
        return self.status != "ok" or self.error is not None


@dataclass
class Task:
    """Unit of work handed to the agent