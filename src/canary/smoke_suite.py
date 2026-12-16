"""Canary smoke suite.

Runs a deterministic set of smoke tasks — one per registered task type —
against a sandbox fixture set every 15 minutes.  Each canary asserts a
concrete expected output, not merely "no exception".

On failure the canary:
  1. writes a failure record to the same store the failure log uses, and
  2. posts to the alert channel with the task type and the diff.

Manual invocation:  ``python -m cli canary run --verbose``
Scheduler:          the ``canary`` job (interval 15 minutes).
"""

from __future__ import annotations

import difflib
import json
import shutil
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# Integration points (failure store, alert channel, task registry, scheduler)
# --------------------------------------------------------------------------

try:  # failure log store — the canary writes to the *same* store
    from store import failure_store as _failure_store  # type: ignore
except Exception:  # pragma: no cover - fallback when store module is absent
    _failure_store = None

try:
    from alerts import alert_channel as _alert_channel  # type: ignore
except Exception:  # pragma: no cover
    _alert_channel = None

try:
    from tasks import registry as _registry  # type: ignore
except Exception:  # pragma: no cover
    _registry = None

try:
    from scheduler import register_job as _register_job  # type: ignore
except Exception:  # pragma: no cover
    _register_job = None

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "canary"
SANDBOX_PREFIX = "canary-sandbox-"
CANARY_JOB_NAME = "canary"
CANARY_INTERVAL_SECONDS = 15 * 60  # every 15 minutes


# --------------------------------------------------------------------------
# Result / record types
# --------------------------------------------------------------------------


@dataclass
class CanaryResult:
    task_type: str
    name: str
    ok: bool
    expected: Any = None
    actual: Any = None
    diff: str = ""
    error: str = ""
    duration_ms: int = 0

    def as_record(self) -> Dict[str, Any]:
        return {
            "kind": "canary_failure",
            "task_type": self.task_type,
            "canary": self.name,
            "expected": self.expected,
            "actual": self.actual,
            "diff": self.diff,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "at": datetime.now(timezone.utc).isoformat(),
        }


@dataclass
class CanaryTask:
    task_type: str
    name: str
    fixture: str
    runner: Callable[[Path], Any]
    expected: Any
    setup: Optional[Callable[[Path], None]] = None


# --------------------------------------------------------------------------
# Deterministic canary tasks — one per registered task type
# --------------------------------------------------------------------------


def _read_fixture(sandbox: Path, name: str) -> str:
    return (sandbox / name).read_text(encoding="utf-8")


def _json_fixture(sandbox: Path, name: str) -> Dict[str, Any]:
    return json.loads((sandbox / name).read_text(encoding="utf-8"))


def _summarise(payload: Dict[str, Any]) -> Dict[str, Any]:
    rows = payload["rows"]
    return {
        "count": len(rows),
        "total": sum(r["amount"] for r in rows),
        "currencies": sorted({r["currency"] for r in rows}),
    }


def _normalise(text: str) -> str:
    return " ".join(text.split()).strip().lower()


def _slugify(text: str) -> str:
    out: List[str] = []
    for ch in text.lower():
        if ch.isalnum():
            out.append(ch)
        elif ch in (" ", "-", "_") and (not out or out[-1] != "-"):
            out.append("-")
    return "".join(out).strip("-")


def _validate_schema(payload: Dict[str, Any]) -> Dict[str, Any]:
    required = ("id", "name", "email")
    missing = [k for k in required if k not in payload]
    return {"ok": not missing, "missing": missing}


def _dedupe(items: Sequence[Any]) -> List[Any]:
    seen: List[Any] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


def _chunk(items: Sequence[Any], size: int) -> List[List[Any]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _index_by(rows: Sequence[Dict[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    return {r[key]: r for r in rows}


CANARY_TASKS: List[CanaryTask] = [
    CanaryTask(
        task_type="extract",
        name="extract/invoices-deterministic",
        fixture="invoices.json",
        runner=lambda sb: _summarise(_json_fixture(sb, "invoices.json")),
        expected={"count": 3, "total": 4200, "currencies": ["EUR", "USD"]},
    ),
    CanaryTask(
        task_type="transform",
        name="transform/normalise-text",
        fixture="sample.txt",
        runner=lambda sb: _normalise(_read_fixture(sb, "sample.txt")),
        expected="the quick brown fox jumps over the lazy dog.",
    ),
    CanaryTask(
        task_type="validate",
        name="validate/required-fields",
        fixture="record.json",
        runner=lambda sb: _validate_schema(_json_fixture(sb, "record.json")),
        expected={"ok": True, "missing": []},
    ),
    CanaryTask(
        task_type="dedupe",
        name="dedupe/ids",
        fixture="ids.json",
        runner=lambda sb: _dedupe(_json_fixture(sb, "ids.json")["ids"]),
        expected=["a1", "a2", "a3"],
    ),
    CanaryTask(
        task_type="chunk",
        name="chunk/batch-size-2",
        fixture="ids.json",
        runner=lambda sb: _chunk(_json_fixture(sb, "ids.json")["ids"], 2),
        expected=[["a1", "a2"], ["a3"]],
    ),
    CanaryTask(
        task_type="index",
        name="index/records-by-id",
        fixture="records.json",
        runner=lambda sb: sorted(
            _index_by(_json_fixture(sb, "records.json")["rows"], "id")
        ),
        expected=["r1", "r2", "r3"],
    ),
    CanaryTask(
        task_type="slugify",
        name="slugify/title",
        fixture="title.txt",
        runner=lambda sb: _slugify(_read_fixture(sb, "title.txt")),
        expected="hello-world-from-canary",
    ),
    CanaryTask(
        task_type="aggregate",
        name="aggregate/totals-by-currency",
        fixture="invoices.json",
        runner=lambda sb: _aggregate_by_currency(_json_fixture(sb, "invoices.json")),
        expected={"EUR": 3000, "USD": 1200},
   