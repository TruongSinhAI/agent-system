```python
"""knowledge/base.py — post-task learning extraction for the task runner.

Adds a post-task hook that runs after every successful completion and calls
``extract_learning(task)``, appending one JSONL line to ``knowledge/base.jsonl``
when the task's ``task_type`` has not already been recorded with
confidence > 0.8.

Dedupe key: ``sha1(task_type + normalized_input_signature)``. Repeats of the
same key increment the existing entry's ``seen_count`` instead of duplicating
rows.

Config flag: ``KB_AUTO_EXTRACT=true`` enables the hook.

CLI: ``kb extract --since 7d --dry-run`` previews what would be captured.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

KB_AUTO_EXTRACT_DEFAULT = "true"
CONFIDENCE_THRESHOLD = 0.8
KB_PATH_DEFAULT = Path("knowledge/base.jsonl")

_TRUE_VALUES = {"1", "true", "yes", "on", "y"}


def kb_auto_extract_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """Return True when KB_AUTO_EXTRACT is set to a truthy value."""
    env = os.environ if env is None else env
    raw = env.get("KB_AUTO_EXTRACT", KB_AUTO_EXTRACT_DEFAULT)
    return str(raw).strip().lower() in _TRUE_VALUES


def kb_path() -> Path:
    return Path(os.environ.get("KB_PATH", str(KB_PATH_DEFAULT)))


# --------------------------------------------------------------------------
# Normalization + dedupe key
# --------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEX_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")


def normalize_input_signature(value: Any) -> str:
    """Collapse an input payload to a stable, low-cardinality signature."""
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)

    text = text.strip().lower()
    text = _UUID_RE.sub("<uuid>", text)
    text = _HEX_RE.sub("<hex>", text)
    text = _NUM_RE.sub("<n>", text)
    text = _WS_RE.sub(" ", text)
    return text


def dedupe_key(task_type: str, input_signature: str) -> str:
    """sha1(task_type + normalized_input_signature)."""
    payload = f"{task_type}{input_signature}".encode("utf-8")
    return hashlib.sha1(payload).hexdigest()


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass
class LearningRecord:
    key: str
    task_type: str
    input_signature: str
    confidence: float
    seen_count: int = 1
    captured_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    last_seen_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, ensure_ascii=False)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "task_type": self.task_type,
            "input_signature": self.input_signature,
            "confidence": self.confidence,
            "seen_count": self.seen_count,
            "captured_at": self.captured_at,
            "last_seen_at": self.last_seen_at,
            "payload": self.payload,
        }


def extract_learning(task: Any) -> Optional[LearningRecord]:
    """Derive a learning record from a completed task.

    Returns ``None`` when the task carries no usable task_type or the
    derived confidence is not above ``CONFIDENCE_THRESHOLD``.
    """
    task_type = getattr(task, "task_type", None)
    if task_type is None and isinstance(task, dict):
        task_type = task.get("task_type")
    if not task_type:
        return None

    confidence = getattr(task, "confidence", None)
    if confidence is None and isinstance(task, dict):
        confidence = task.get("confidence")
    try:
        confidence = float(confidence) if confidence is not None else 0.0
    except (TypeError, ValueError):
        confidence = 0.0

    if confidence <= CONFIDENCE_THRESHOLD:
        return None

    raw_input = getattr(task, "input_signature", None)
    if raw_input is None and isinstance(task, dict):
        raw_input = task.get("input_signature", task.get("input"))
    signature = normalize_input_signature(raw_input)

    return LearningRecord(
        key=dedupe_key(str(task_type), signature),
        task_type=str(task_type),
        input_signature=signature,
        confidence=confidence,
        payload={
            "task_id": getattr(task, "task_id", None)
            if not isinstance(task, dict)
            else task.get("task_id"),
        },
    )


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------


class KnowledgeBase:
    """Append-only JSONL store keyed by dedupe key."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or kb_path()

    def _read(self) -> Iterator[Dict[str, Any]]:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    print(
                        f"[kb] skipping malformed line {lineno} in {self.path}",
                        file=sys.stderr,
                    )

    def index(self) -> Dict[str, Dict[str, Any]]:
        """Last-write-wins index of records by dedupe key."""
        return {str(row["key"]): row for row in self._read() if "key" in row}

    def upsert(self, record: LearningRecord, dry_run: bool = False) -> str:
        """Append a new line or bump ``seen_count`` on an existing key.

        Returns ``"created"`` or ``"incremented"``.
        """
        existing = self.index().get(record.key)
        if existing is not None:
            record.seen_count = int(existing.get("seen_count", 1)) + 1
            record.captured_at = existing.get("captured_at", record.captured_at)
            record.last_seen_at = datetime.now(timezone.utc).isoformat()
            action = "incremented"
        else:
            action = "created"

        if not dry_run:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(record.to_json() + "\n")
        return action


# --------------------------------------------------------------------------
# Post-task hook
# --------------------------------------------------------------------------


def post_task_hook(task: Any, *, dry_run: bool = False) -> Optional[str]:
    """Run after every successful task completion.

    No-op unless ``KB_AUTO_EXTRACT`` is truthy. Returns the action taken
    (``"created"``/``"incremented"``) or ``None`` when nothing was captured.
    """
    if not kb_auto_extract_enabled():
        return None

    record = extract_learning(task)
    if record is None:
        return None

    return KnowledgeBase().upsert(record, dry_run=dry_run)


# --------------------------------------------------------------------------
# Task runner wiring
# --------------------------------------------------------------------------


def run_task(task: Any, runner) -> Any:
    """Execute ``runner(task)`` and fire the post-task hook in ``finally``.

    The hook only records on successful