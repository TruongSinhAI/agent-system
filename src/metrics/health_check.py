```python
"""Self-monitoring guard for the knowledge base pipeline.

Runs daily and flags three hygiene conditions:

  (a) the knowledge base holds 0 entries while more than 20 tasks exist,
  (b) ingestion has lagged more than 15 minutes behind task completion,
  (c) compiled.yaml is older than the newest .jsonl entry.

Each finding is emitted as a WARNING-level log line and is also returned
so it can be surfaced in the daily report under a "System Hygiene" section.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, List, Optional

logger = logging.getLogger(__name__)

# --- thresholds -----------------------------------------------------------
EMPTY_KB_TASK_THRESHOLD = 20      # (a) task count above which 0 entries is fatal
INGESTION_LAG_LIMIT = timedelta(minutes=15)   # (b) allowed lag
COMPILED_STALENESS_TOLERANCE = timedelta(seconds=0)  # (c) must be >= newest jsonl

DEFAULT_KB_DIR = Path("knowledge")
DEFAULT_COMPILED = DEFAULT_KB_DIR / "compiled.yaml"
DEFAULT_JSONL_GLOB = "*.jsonl"

HYGIENE_SECTION_TITLE = "System Hygiene"


@dataclass
class HygieneFinding:
    """A single flagged condition."""

    code: str          # "empty_kb" | "ingestion_lag" | "stale_compiled"
    message: str
    detail: str = ""

    def as_log_line(self) -> str:
        if self.detail:
            return f"[{self.code}] {self.message} -- {self.detail}"
        return f"[{self.code}] {self.message}"


@dataclass
class HealthReport:
    ran_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    findings: List[HygieneFinding] = field(default_factory=list)

    @property
    def healthy(self) -> bool:
        return not self.findings

    def section_lines(self) -> List[str]:
        """Lines for the daily report's 'System Hygiene' section."""
        if self.healthy:
            return [f"{HYGIENE_SECTION_TITLE}: OK (no findings)"]
        lines = [f"{HYGIENE_SECTION_TITLE}: {len(self.findings)} finding(s)"]
        lines.extend(f"  - {f.as_log_line()}" for f in self.findings)
        return lines


# --- helpers ---------------------------------------------------------------

def _count_kb_entries(kb_dir: Path) -> int:
    if not kb_dir.exists():
        return 0
    return sum(1 for p in kb_dir.rglob("*") if p.is_file() and p.suffix in {".jsonl", ".yaml", ".yml"})


def _count_tasks(tasks: Iterable[object] | int | None) -> int:
    if tasks is None:
        return 0
    if isinstance(tasks, int):
        return tasks
    return sum(1 for _ in tasks)


def _newest_jsonl_mtime(kb_dir: Path) -> Optional[datetime]:
    newest: Optional[datetime] = None
    if not kb_dir.exists():
        return None
    for path in kb_dir.rglob(DEFAULT_JSONL_GLOB):
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if newest is None or mtime > newest:
            newest = mtime
    return newest


def _compiled_mtime(compiled: Path) -> Optional[datetime]:
    if not compiled.exists():
        return None
    try:
        return datetime.fromtimestamp(compiled.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


# --- main guard ------------------------------------------------------------

def check_knowledge_health(
    *,
    kb_dir: Path = DEFAULT_KB_DIR,
    compiled: Path = DEFAULT_COMPILED,
    task_count: Iterable[object] | int | None = None,
    last_task_completed_at: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> HealthReport:
    """Run the daily hygiene guard and return a :class:`HealthReport`.

    Parameters
    ----------
    kb_dir:
        Directory holding knowledge base entries and ``*.jsonl`` ingestion files.
    compiled:
        Path to the compiled artifact that must not predate newest jsonl entry.
    task_count:
        Number of tasks (or an iterable of them) used for condition (a).
    last_task_completed_at:
        Timestamp of the most recent task completion, used for condition (b).
    now:
        Reference time; defaults to the current UTC time.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    report = HealthReport(ran_at=now)

    # (a) empty knowledge base with a busy task queue
    entries = _count_kb_entries(kb_dir)
    tasks = _count_tasks(task_count)
    if entries == 0 and tasks > EMPTY_KB_TASK_THRESHOLD:
        finding = HygieneFinding(
            code="empty_kb",
            message="knowledge base is empty while task count is high",
            detail=f"entries=0, tasks={tasks} (threshold {EMPTY_KB_TASK_THRESHOLD})",
        )
        report.findings.append(finding)
        logger.warning(finding.as_log_line())

    # (b) ingestion lagging behind task completion
    if last_task_completed_at is not None:
        if last_task_completed_at.tzinfo is None:
            last_task_completed_at = last_task_completed_at.replace(tzinfo=timezone.utc)
        lag = now - last_task_completed_at
        if lag > INGESTION_LAG_LIMIT:
            finding = HygieneFinding(
                code="ingestion_lag",
                message="ingestion has lagged behind task completion",
                detail=f"lag={lag} (limit {INGESTION_LAG_LIMIT})",
            )
            report.findings.append(finding)
            logger.warning(finding.as_log_line())

    # (c) compiled.yaml older than newest jsonl entry
    newest_jsonl = _newest_jsonl_mtime(kb_dir)
    compiled_mtime = _compiled_mtime(compiled)
    if newest_jsonl is not None and (compiled_mtime is None or compiled_mtime < newest_jsonl - COMPILED_STALENESS_TOLERANCE):
        detail = (
            "compiled.yaml missing"
            if compiled_mtime is None
            else f"compiled={compiled_mtime.isoformat()}, newest_jsonl={newest_jsonl.isoformat()}"
        )
        finding = HygieneFinding(
            code="stale_compiled",
            message="compiled.yaml is older than the newest jsonl entry",
            detail=detail,
        )
        report.findings.append(finding)
        logger.warning(finding.as_log_line())

    if report.healthy:
        logger.debug("check_knowledge_health: no findings")

    return report


# --- daily report integration ---------------------------------------------

def render_hygiene_section(report: HealthReport) -> str:
    """Render the 'System Hygiene' block for the daily report."""
    return "\n".join(report.section_lines())


def daily_check(
    *,
    report_sink: Optional[Callable[[List[str]], None]] = None,
    **kwargs,
) -> HealthReport:
    """Convenience wrapper: run the guard and push its section into the daily report."""
    report = check_knowledge_health(**kwargs)
    if report_sink is not None:
        report_sink(report.section_lines())
    return report
```