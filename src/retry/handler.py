```python
#!/usr/bin/env python3
"""Task executor + scheduler with a synthetic canary probe.

The canary is a scheduled job that runs one known-good trivial task every
15 minutes and records the result.  If the canary fails, an alert is raised
immediately rather than waiting for a real task to fail.

The executor also supports ``--dry-run``, which validates prompt assembly,
tool availability, and knowledge-base read access without performing any
side effects.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

CANARY_INTERVAL_MINUTES = 15
CANARY_JOB_NAME = "synthetic-canary"
CANARY_HISTORY_PATH = Path(os.environ.get("CANARY_HISTORY", "canary_history.jsonl"))
ALERT_WEBHOOK = os.environ.get("ALERT_WEBHOOK", "")
KB_ROOT = Path(os.environ.get("KB_ROOT", "knowledge_base"))

TRIVIAL_CANARY_TASK = {
    "id": "canary-trivial",
    "prompt": "Reply with the single word: OK",
    "expected_output_contains": "OK",
    "tools": [],
    "side_effects": False,
}


# --------------------------------------------------------------------------
# Result / alert plumbing
# --------------------------------------------------------------------------


@dataclass
class ProbeResult:
    job: str
    started_at: dt.datetime
    finished_at: dt.datetime
    ok: bool
    detail: str = ""
    dry_run: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job": self.job,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "ok": self.ok,
            "detail": self.detail,
            "dry_run": self.dry_run,
        }


def record_result(result: ProbeResult) -> None:
    """Append a canary outcome to the durable history log."""
    try:
        CANARY_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with CANARY_HISTORY_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(result.to_dict()) + "\n")
    except OSError:
        # Never let logging break the probe itself.
        pass


def raise_alert(result: ProbeResult) -> None:
    """Alert immediately on canary failure; do not wait for a real task."""
    message = (
        f"[CANARY FAIL] {result.job} at {result.finished_at.isoformat()}: "
        f"{result.detail}"
    )
    print(message, file=sys.stderr)
    if ALERT_WEBHOOK:
        try:
            import urllib.request

            req = urllib.request.Request(
                ALERT_WEBHOOK,
                data=json.dumps({"text": message}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)
        except Exception:  # pragma: no cover - alerting must not raise
            traceback.print_exc()


# --------------------------------------------------------------------------
# Dry-run validation
# --------------------------------------------------------------------------


@dataclass
class ValidationReport:
    prompt_ok: bool = True
    tools_ok: bool = True
    kb_ok: bool = True
    notes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.prompt_ok and self.tools_ok and self.kb_ok


def assemble_prompt(task: Dict[str, Any]) -> str:
    """Pure function: builds the prompt text without touching anything."""
    return task.get("prompt", "").strip()


def validate_prompt_assembly(task: Dict[str, Any], report: ValidationReport) -> None:
    prompt = assemble_prompt(task)
    if not prompt:
        report.prompt_ok = False
        report.notes.append("prompt assembly produced an empty string")
    if len(prompt) > 32_000:
        report.prompt_ok = False
        report.notes.append("prompt exceeds 32k character budget")


def validate_tool_availability(
    task: Dict[str, Any], report: ValidationReport
) -> None:
    for tool in task.get("tools", []) or []:
        if shutil.which(str(tool)) is None:
            report.tools_ok = False
            report.notes.append(f"tool not available on PATH: {tool}")


def validate_kb_read_access(report: ValidationReport) -> None:
    if not KB_ROOT.exists():
        report.kb_ok = False
        report.notes.append(f"knowledge base missing: {KB_ROOT}")
        return
    probe = KB_ROOT / ".read_probe"
    try:
        with tempfile.NamedTemporaryFile(dir=KB_ROOT, delete=False) as tmp:
            tmp.write(b"")
            tmp_path = Path(tmp.name)
        if not os.access(KB_ROOT, os.R_OK):
            report.kb_ok = False
            report.notes.append("knowledge base not readable")
        tmp_path.unlink(missing_ok=True)
    except OSError as exc:
        report.kb_ok = False
        report.notes.append(f"knowledge base read probe failed: {exc}")


def dry_run(task: Dict[str, Any]) -> ValidationReport:
    report = ValidationReport()
    validate_prompt_assembly(task, report)
    validate_tool_availability(task, report)
    validate_kb_read_access(report)
    return report


# --------------------------------------------------------------------------
# Executor
# --------------------------------------------------------------------------


def execute_task(
    task: Dict[str, Any],
    *,
    dry_run: bool = False,
    runner: Optional[Callable[[str], str]] = None,
) -> ProbeResult:
    started = dt.datetime.now(dt.timezone.utc)

    if dry_run:
        report = dry_run(task)
        return ProbeResult(
            job=task.get("id", "task"),
            started_at=started,
            finished_at=dt.datetime.now(dt.timezone.utc),
            ok=report.ok,
            detail="; ".join(report.notes) or "dry-run validation passed",
            dry_run=True,
        )

    try:
        prompt = assemble_prompt(task)
        if not prompt:
            raise ValueError("empty prompt")
        output = runner(prompt) if runner else ""
        expected = task.get("expected_output_contains")
        if expected and expected not in output:
            raise ValueError(f"expected {expected!r} in output, got {output!r}")
        return ProbeResult(
            job=task.get("id", "task"),
            started_at=started,
            finished_at=dt.datetime.now(dt.timezone.utc),
            ok=True,
            detail="canary task completed",
        )
    except Exception as exc:  # noqa: BLE001 - canary must capture everything
        return ProbeResult(
            job=task.get("id", "task"),
            started_at=started,
            finished_at=dt.datetime.now(dt.timezone.utc),
            ok=False,
            detail=f"{type(exc).__name__}: {exc}",
        )


def run_canary(*, dry_run: bool = False, runner=None) -> ProbeResult:
    result = execute_task(TRIVIAL_CANARY_TASK, dry_run=dry_run, runner=runner)
    record_result(result)
    if not result.ok:
        raise_alert(result)
    return result


# --------------------------------------------------------------------------
# Scheduler
# --------------------------------------------------------------------------


def schedule_canary(*, dry_run: bool = False, runner=None, iterations: int = 1) -> None:
    """Run the canary every CANARY_INTERVAL_MINUTES."""
    import time

    for i in range(iterations):
        run_canary(dry_run=dry_run, runner=runner)
        if i + 1 < iterations:
            time.sleep(CANARY_INTERVAL_MINUTES * 60)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Task executor with canary