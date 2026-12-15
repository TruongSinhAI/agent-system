```python
"""
task_runner.py — task execution with a structured failure recorder,
heartbeat emission, and a liveness/anomaly self-check.

Design notes
------------
The failure recorder is *not* optional and is not conditional on the caller
remembering to invoke it: every task passes through `run_task()`, which wraps
execution in try/except and emits exactly one record per outcome.

Two independent signals are monitored by `self_check()`:

1. HEARTBEAT STALENESS — no heartbeat written within HEARTBEAT_STALE_SECONDS
   (15 minutes) while the runner is expected to be alive.

2. FAILURE-LOG ANOMALY — task volume > 0 but no write to
   logs/failures/*.jsonl within FAILURE_LOG_MAX_AGE_SECONDS (7 days). Genuine
   zero-failure operation for a full week is possible, so this is reported as
   an *anomaly requiring confirmation*, not a hard failure: the common cause is
   an exception handler being bypassed (bare `except: pass`, sys.exit(),
   os._exit(), signal death, or a code path that returns before reaching the
   recorder), which silently suppresses the record.

Both checks fail *loud* via `alert()` and are safe to call from a cron job,
a supervisor loop, or the health endpoint.
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LOG_DIR = Path(os.environ.get("TASK_LOG_DIR", "logs"))
FAILURE_DIR = LOG_DIR / "failures"
HEARTBEAT_PATH = LOG_DIR / "heartbeat.jsonl"
STATE_PATH = LOG_DIR / "recorder_state.json"

HEARTBEAT_STALE_SECONDS = 15 * 60          # 15 minutes
FAILURE_LOG_MAX_AGE_SECONDS = 7 * 24 * 60 * 60  # 7 days

FAILURE_RECORD_SCHEMA_VERSION = 1

# Maximum stack trace text embedded inline; anything longer is spilled to a
# side file and referenced by `stack_ref`.
INLINE_STACK_LIMIT = 4096
STACK_SPILL_DIR = FAILURE_DIR / "stacks"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(ts: Optional[float] = None) -> str:
    return (datetime.fromtimestamp(ts, timezone.utc) if ts is not None
            else _utcnow()).isoformat()


def _atomic_write_lines(path: Path, lines: List[str]) -> None:
    """Append-only JSONL writer that never leaves a torn trailing line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line.rstrip("\n") + "\n")
            fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------

def alert(severity: str, code: str, message: str, **details: Any) -> None:
    """Emit an alert to stderr and to logs/alerts.jsonl.

    Never raises: an alerting failure must not take down the runner.
    """
    payload = {
        "timestamp": _iso(),
        "severity": severity,
        "code": code,
        "message": message,
        "details": details,
    }
    line = json.dumps(payload, separators=(",", ":"), default=str)
    try:
        sys.stderr.write("[ALERT:%s] %s\n" % (code, message))
    except Exception:
        pass
    try:
        _atomic_write_lines(LOG_DIR / "alerts.jsonl", [line])
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Failure recorder
# ---------------------------------------------------------------------------

@dataclass
class FailureRecord:
    timestamp: str
    task_id: str
    task_type: str
    stage_failed: str
    error_class: str
    error_message: str
    stack_ref: str
    retry_count: int
    resolved_bool: bool
    # Extra, non-schema diagnostic fields (kept separate so the nine required
    # keys above stay stable for downstream consumers).
    schema_version: int = FAILURE_RECORD_SCHEMA_VERSION
    outcome: str = "failure"          # "failure" | "success" (audit-only)
    duration_s: Optional[float] = None
    host: str = field(default_factory=lambda: os.environ.get("HOSTNAME", ""))
    pid: int = field(default_factory=os.getpid)

    def to_json(self) -> str:
        return json.dumps(self.__dict__, separators=(",", ":"), default=str)


class FailureRecorder:
    """Writes one JSONL record per task outcome to logs/failures/*.jsonl."""

    def __init__(self,
                 failure_dir: Path = FAILURE_DIR,
                 heartbeat_path: Path = HEARTBEAT_PATH,
                 state_path: Path = STATE_PATH) -> None:
        self.failure_dir = Path(failure_dir)
        self.heartbeat_path = Path(heartbeat_path)
        self.state_path = Path(state_path)
        self.failure_dir.mkdir(parents=True, exist_ok=True)
        STACK_SPILL_DIR.mkdir(parents=True, exist_ok=True)

    # -- paths ------------------------------------------------------------

    def _shard_path(self) -> Path:
        """Daily shard: failures-YYYY-MM-DD.jsonl."""
        return self.failure_dir / "failures-%s.jsonl" % _utcnow().strftime("%Y-%m-%d")

    # -- state ------------------------------------------------------------

    def _load_state(self) -> Dict[str, Any]:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_state(self, state: Dict[str, Any]) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(state, default=str), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except Exception as exc:  # state bookkeeping must not break recording
            alert("warn", "STATE_WRITE_FAILED",
                  "could not persist recorder state", error=str(exc))

    # -- public API -------------------------------------------------------

    def record_failure(self, *,
                       task_id: str,
                       task_type: str,
                       stage_failed: str,
                       exc: BaseException,
                       retry_count: int = 0,
                       resolved_bool: bool = False,
                       duration_s: Optional[float] = None) -> FailureRecord:
        record = self._build_record(
            outcome="failure",
            task_id=task_id,
            task_type=task_type,
            stage_failed=stage_failed,
            error_class=type(exc).__name__,
            error_message=str(exc) or "<no message>",
            exc=exc,
            retry_count=retry_count,
            resolved_bool=resolved_bool,
            duration_s=duration_s,
        )
        self._emit(record)
        self._bump_counters(failures=1)
        return record

    def record_success(self, *,
                       task_id: str,
                       task_type: str,
                       stage_failed: Optional[str] = None,
                       duration_s: Optional[float] = None) -> FailureRecord:
        """Audit-only record so the failure log is provably writable.

        Writing a success row guarantees that a healthy runner leaves a fresh
        mtime on the failure log every day, which is what makes the 7-day
        anomaly check in `self_check()` meaningful rather than ambiguous.
        """
        record = self._build_record(
            outcome="success",
            task_id=task_id,
            task_type=task_type,
            stage_failed=stage_failed or "",
            error_class="None",
            error_message="",
            exc=None,
            retry_count=0,
            resolved_bool=True,
            duration_s=duration_s,
        )
        self._emit(record)
        self._bump_counters(successes=1)
        return record

    def beat(self, *, task_id: str, task_type: str,