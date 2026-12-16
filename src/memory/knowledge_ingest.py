```python
"""Post-task knowledge ingestion hook.

Runs after every task whose status == "success", extracts a compact
signature of the run, and upserts it into a git-versionable knowledge
store backed by ``knowledge/entries/*.json``.

Entry schema
------------
{
  "id":              str,   # stable slug: <category>--<task_type>
  "category":        str,
  "pattern":         str,
  "steps":           [str],
  "tools":           [str],
  "avg_duration_ms": int,
  "hit_count":       int,
  "last_used":       str,   # ISO-8601 UTC
  "created_at":      str    # ISO-8601 UTC
}

Deduplication key is (category, task_type). Repeated similar tasks
collapse into a single entry whose hit_count is incremented and whose
avg_duration_ms is recomputed as a running mean.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

log = logging.getLogger("knowledge.hooks")

ENTRY_SCHEMA_VERSION = 1
DEFAULT_KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge/entries"))
SLUG_RE = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(*parts: str) -> str:
    raw = "--".join(p.strip() for p in parts if p and p.strip())
    slug = SLUG_RE.sub("-", raw.lower()).strip("-")
    return slug or "unnamed"


def _as_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value]
    return [str(value)]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get(record: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return default


def inputs_hash(record: Mapping[str, Any]) -> str:
    """Stable hash of the task inputs, used for pattern grouping."""
    payload = json.dumps(
        _get(record, "inputs", default={}), sort_keys=True, default=str
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


# ---------------------------------------------------------------------------
# store
# ---------------------------------------------------------------------------

class KnowledgeStore:
    """File-per-entry JSON store under ``knowledge/entries/``."""

    def __init__(self, directory: Path | str = DEFAULT_KNOWLEDGE_DIR) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        seed_file = self.directory / ".gitkeep"
        if not seed_file.exists():
            seed_file.write_text("")

    # -- io ---------------------------------------------------------------

    def _path(self, entry_id: str) -> Path:
        return self.directory / f"{entry_id}.json"

    def read(self, entry_id: str) -> dict | None:
        path = self._path(entry_id)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("corrupt knowledge entry %s: %s", path, exc)
            return None

    def write(self, entry: dict) -> None:
        """Atomic write so git diffs stay clean and reads never see halves."""
        path = self._path(entry["id"])
        fd, tmp = tempfile.mkstemp(dir=str(self.directory), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(entry, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def all_entries(self) -> Iterable[dict]:
        for path in sorted(self.directory.glob("*.json")):
            try:
                yield json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue

    # -- upsert -----------------------------------------------------------

    def upsert(
        self,
        category: str,
        task_type: str,
        pattern: str,
        steps: list,
        tools: list,
        duration_ms: int,
    ) -> dict:
        entry_id = _slug(category, task_type)
        existing = self.read(entry_id)
        now = _now()

        if existing is None:
            entry = {
                "id": entry_id,
                "category": category,
                "pattern": pattern,
                "steps": steps,
                "tools": tools,
                "avg_duration_ms": max(duration_ms, 0),
                "hit_count": 1,
                "last_used": now,
                "created_at": now,
            }
        else:
            hits = _as_int(existing.get("hit_count"), 1)
            prev_avg = _as_int(existing.get("avg_duration_ms"), 0)
            new_hits = hits + 1
            entry = {
                "id": entry_id,
                "category": category,
                "pattern": pattern or existing.get("pattern", ""),
                "steps": steps or existing.get("steps", []),
                "tools": tools or existing.get("tools", []),
                "avg_duration_ms": int(
                    (prev_avg * hits + max(duration_ms, 0)) / new_hits
                ),
                "hit_count": new_hits,
                "last_used": now,
                "created_at": existing.get("created_at", now),
            }

        self.write(entry)
        return entry


# ---------------------------------------------------------------------------
# hook
# ---------------------------------------------------------------------------

_STORE = KnowledgeStore()


def get_store() -> KnowledgeStore:
    return _STORE


def ingest_success(task_record: Mapping[str, Any], store: KnowledgeStore | None = None) -> dict | None:
    """Post-task hook. Never raises: ingestion is best-effort."""
    store = store or _STORE
    try:
        if task_record.get("status") != "success":
            return None

        task_type = str(_get(task_record, "task_type", "type", default="unknown"))
        category = str(_get(task_record, "category", default=task_type))
        pattern = str(
            _get(
                task_record,
                "pattern",
                default=f"{task_type}:{inputs_hash(task_record)}",
            )
        )
        steps = _as_list(_get(task_record, "plan_steps", "steps", default=[]))
        tools = _as_list(_get(task_record, "tool_calls", "tools", default=[]))
        duration_ms = _as_int(_get(task_record, "duration_ms", "elapsed_ms", default=0))

        entry = store.upsert(category, task_type, pattern, steps, tools, duration_ms)
        log.debug("knowledge ingest %s (hit_count=%s)", entry["id"], entry["hit_count"])
        return entry
    except Exception as exc:  # noqa: BLE001 - hook must never break the task
        log.warning("knowledge ingest failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# executor wiring
# ---------------------------------------------------------------------------

def with_knowledge_ingest(executor: Callable[[Mapping[str, Any]], Any]) -> Callable[[Mapping[str, Any]], Any]:
    """Wrap a task executor so ingestion runs in the finally block.

    The hook is invoked after the task body completes (success or failure)
    and swallows its own errors, so it never blocks or masks a task result.
    """

    def run(task_record