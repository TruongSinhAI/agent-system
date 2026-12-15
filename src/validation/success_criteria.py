```python
"""Post-check verification layer for task execution results.

Adds a `verify_output(task, result)` post-check that runs AFTER the existing
success determination. It never rewrites a result; it only flags suspected
false positives so they can be recorded as `success=true, verified=false`.

Shadow mode: for the first 7 days the check only logs. No threshold is
enforced and no alerting fires until the shadow window expires.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

log = logging.getLogger("kb.verify")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

MIN_CONTENT_CHARS = 20
SHADOW_DAYS = 7

EXCEPTION_MARKERS = (
    "Traceback (most recent call last)",
    "Exception:",
    "Error:",
    "raise ",
    "Stack trace",
    "  File \"",
)

TERMINAL_TOOLS = {
    "generate_content": "generate_content",
    "write_file": "write_file",
    "patch_file": "patch_file",
    "run_command": "run_command",
    "reply": "reply",
}

CONTENT_TASK_TYPES = frozenset(
    {
        "generate",
        "write",
        "summarize",
        "draft",
        "refactor",
        "explain",
        "transform",
    }
)

SHADOW_START: Optional[datetime] = None


def shadow_start() -> datetime:
    """Lazily pin the shadow-mode start instant (7 days from first use)."""
    global SHADOW_START
    if SHADOW_START is None:
        SHADOW_START = datetime.now(timezone.utc)
    return SHADOW_START


def in_shadow_mode(now: Optional[datetime] = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return now < shadow_start() + timedelta(days=SHADOW_DAYS)


# --------------------------------------------------------------------------
# Result shapes
# --------------------------------------------------------------------------


@dataclass
class Verification:
    verified: bool = True
    reasons: List[str] = field(default_factory=list)
    shadow: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return {
            "verified": self.verified,
            "reasons": list(self.reasons),
            "shadow": self.shadow,
        }


# --------------------------------------------------------------------------
# The post-check
# --------------------------------------------------------------------------


def _body_of(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in ("output", "body", "text", "content", "result", "response"):
            value = result.get(key)
            if isinstance(value, str):
                return value
        return ""
    return str(result)


def _tool_sequence(result: Any) -> Sequence[str]:
    if isinstance(result, dict):
        seq = result.get("tool_sequence") or result.get("tools") or []
        if isinstance(seq, (list, tuple)):
            return [str(t) for t in seq]
    return []


def _expects_terminal(task: Any) -> Optional[str]:
    if not isinstance(task, dict):
        return None
    expected = task.get("expected_terminal_tool") or task.get("terminal_tool")
    if expected:
        return str(expected)
    task_type = str(task.get("task_type", ""))
    return TERMINAL_TOOLS.get(task_type)


def _expects_generated_content(task: Any) -> bool:
    if not isinstance(task, dict):
        return False
    if task.get("expects_content") is True:
        return True
    return str(task.get("task_type", "")) in CONTENT_TASK_TYPES


def verify_output(task: Any, result: Any) -> Verification:
    """Flag suspected false positives. Never mutates `result`."""
    reasons: List[str] = []
    body = _body_of(result)

    if not body.strip():
        reasons.append("empty_output")
    elif len(body) < MIN_CONTENT_CHARS and _expects_generated_content(task):
        reasons.append("too_short")

    if any(marker in body for marker in EXCEPTION_MARKERS):
        reasons.append("exception_text")

    expected_tool = _expects_terminal(task)
    if expected_tool:
        seq = _tool_sequence(result)
        if not seq or seq[-1] != expected_tool:
            reasons.append("missing_terminal_tool")

    shadow = in_shadow_mode()
    verified = not reasons

    if reasons:
        log.info(
            "verify_output flag task_id=%s reasons=%s shadow=%s",
            _task_id(task),
            ",".join(reasons),
            shadow,
        )
        if not shadow:
            log.warning(
                "verify_output unverified (post-shadow) task_id=%s reasons=%s",
                _task_id(task),
                ",".join(reasons),
            )

    return Verification(verified=verified, reasons=reasons, shadow=shadow)


def _task_id(task: Any) -> Any:
    if isinstance(task, dict):
        return task.get("id") or task.get("task_id")
    return getattr(task, "id", None)


# --------------------------------------------------------------------------
# Integration: run after the existing success determination
# --------------------------------------------------------------------------


def record(task: Any, result: Any, success: bool) -> Dict[str, Any]:
    """Wrap an already-decided outcome. `success` is preserved as-is."""
    verification = verify_output(task, result)
    return {
        "task": task,
        "success": bool(success),
        "verified": verification.verified,
        "verification": verification.as_dict(),
    }


# --------------------------------------------------------------------------
# Reporting: unverified_rate per task_type
# --------------------------------------------------------------------------


class UnverifiedTally:
    """Accumulates success/verified counts per task_type."""

    def __init__(self) -> None:
        self._success: Dict[str, int] = {}
        self._unverified: Dict[str, int] = {}

    def add(self, task: Any, verified: bool) -> None:
        key = str(task.get("task_type", "unknown")) if isinstance(task, dict) else "unknown"
        self._success[key] = self._success.get(key, 0) + 1
        if not verified:
            self._unverified[key] = self._unverified.get(key, 0) + 1

    def unverified_rate(self, task_type: str) -> float:
        total = self._success.get(task_type, 0)
        if not total:
            return 0.0
        return self._unverified.get(task_type, 0) / total

    def stats(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for task_type, total in self._success.items():
            out[task_type] = {
                "success_count": total,
                "unverified_count": self._unverified.get(task_type, 0),
                "unverified_rate": self.unverified_rate(task_type),
            }
        return out


tally = UnverifiedTally()


def kb_stats() -> Dict[str, Any]:
    """`kb stats` payload: per-task_type success counts and unverified_rate."""
    return {
        "shadow_mode": in_shadow_mode(),
        "shadow_ends": (shadow_start() + timedelta(days=SHADOW_DAYS)).isoformat(),
        "by_task_type": tally.stats(),
    }


def efficiency_widget() -> Dict[str, Any]:
    """Efficiency widget payload: separate unverified_rate per task_type."""
    return {
        "unverified_rate": {k: v["unverified_rate"] for k, v in tally.stats().items()},
        "alerting": not in_shadow_mode(),
    }
```