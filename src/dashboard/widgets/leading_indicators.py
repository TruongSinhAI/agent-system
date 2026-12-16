"""Leading-indicator dashboard widget.

The old widget showed a single "success rate" number.  That number has been
pinned at 100.0% for weeks, so it carries no signal at all.  This widget
replaces it with metrics that actually move:

  1. first-attempt success rate   -- tasks that finished with zero retries
  2. p50 / p95 duration and token cost, broken down per task_type
  3. retry / correction count trend over the trailing 7 days
  4. knowledge-base growth curve + retrieval-hit rate
     (how often an injected KB entry was actually used)
  5. a 7-day sparkline for every metric above

Everything is backed by an append-only ``metrics.jsonl`` writer that is invoked
from the *same* post-task hook as ``auto_capture``, so there is no second hook
to keep in sync and no extra latency on the hot path (writes are buffered and
flushed once per task).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

METRICS_FILENAME = "metrics.jsonl"
DEFAULT_WINDOW_DAYS = 7
MAX_LINE_BYTES = 64 * 1024

SPARK_RAMP = "▁▂▃▄▅▆▇█"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def metrics_path(root: Optional[os.PathLike | str] = None) -> Path:
    base = Path(root) if root else Path(os.environ.get("AGENT_STATE_DIR", ".agent"))
    return base / METRICS_FILENAME


# --------------------------------------------------------------------------
# writer
# --------------------------------------------------------------------------


class MetricsWriter:
    """Append-only JSONL writer.

    One line per event.  ``kind`` is either ``"task"`` (a finished task) or
    ``"kb_add"`` (a knowledge-base entry was created).  Buffered, flushed once
    per task, and never raises into the caller -- a broken metric must not be
    able to break a task.
    """

    def __init__(self, path: Path, *, fsync: bool = False) -> None:
        self.path = path
        self._fsync = fsync
        self._lock = threading.Lock()
        self._fh = None
        self._dirty = False

    # -- internals ---------------------------------------------------------

    def _ensure_open(self):
        if self._fh is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a", encoding="utf-8")
        return self._fh

    def _write(self, record: Dict[str, Any]) -> None:
        record.setdefault("ts", _now().isoformat(timespec="seconds"))
        try:
            line = json.dumps(record, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            line = json.dumps({"ts": record.get("ts"), "kind": record.get("kind"),
                               "error": "unserializable"}, separators=(",", ":"))
        if len(line) > MAX_LINE_BYTES:
            line = line[:MAX_LINE_BYTES]
        with self._lock:
            fh = self._ensure_open()
            fh.write(line + "\n")
            self._dirty = True

    # -- public ------------------------------------------------------------

    def task(self, **fields: Any) -> None:
        """Record one finished task."""
        rec = {"kind": "task"}
        rec.update(fields)
        self._write(rec)
        self.flush()

    def kb_add(self, *, entry_id: str, task_type: Optional[str] = None,
               source: Optional[str] = None) -> None:
        """Record one new knowledge-base entry (drives the growth curve)."""
        self._write({"kind": "kb_add", "entry_id": entry_id,
                     "task_type": task_type, "source": source})
        self.flush()

    def flush(self) -> None:
        with self._lock:
            if self._fh is not None and self._dirty:
                self._fh.flush()
                if self._fsync:
                    os.fsync(self._fh.fileno())
                self._dirty = False

    def close(self) -> None:
        with self._lock:
            self.flush()
            if self._fh is not None:
                self._fh.close()
                self._fh = None


# --------------------------------------------------------------------------
# post-task hook (shared with auto_capture)
# --------------------------------------------------------------------------


def _extract_kb_usage(result: Any) -> List[str]:
    """Which injected KB entries were actually used.

    Prefers an explicit ``kb_used`` list produced by the agent; otherwise falls
    back to citation markers (``[kb:<id>]``) found in the final output.
    """
    if isinstance(result, dict):
        used = result.get("kb_used")
        if isinstance(used, list):
            return [str(u) for u