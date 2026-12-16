```python
"""
knowledge_seeder.py

Automatic knowledge-base seeder.

Runs at the end of every task batch. It replays the run log, extracts
(task_type, tool_sequence, parameters, duration, outcome) for every task,
and upserts a normalized entry into the knowledge store:

    {
        id, task_signature, tool_chain, avg_duration_ms,
        success_count, failure_count, last_used, tags
    }

Because the upsert is idempotent and derived purely from the log, the seeder
can be re-run safely. The initial backfill replays today's 559 tasks so the KB
goes from 0 entries to a populated baseline instead of staying empty.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

RUN_LOG_PATH = Path(os.environ.get("RUN_LOG_PATH", "logs/run_log.jsonl"))
KB_PATH = Path(os.environ.get("KB_PATH", "data/knowledge_store.json"))
BACKFILL_DATE = os.environ.get("KB_BACKFILL_DATE")  # ISO date, defaults to today
EXPECTED_BACKFILL_TASKS = 559

# Parameters that are noise for signature purposes (paths, ids, timestamps...).
VOLATILE_PARAM_KEYS = {
    "path", "filepath", "filename", "dir", "cwd", "url", "id", "uuid",
    "timestamp", "ts", "created_at", "updated_at", "session_id", "trace_id",
    "request_id", "nonce", "seed",
}

# Parameters whose value is stable enough to keep in the normalized signature.
SIGNIFICANT_PARAM_KEYS = {"mode", "strategy", "limit", "depth", "format", "language"}


# --------------------------------------------------------------------------
# Run log record model
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RunRecord:
    """One line of the run log, already coerced into a usable shape."""

    task_id: str
    task_type: str
    tool_sequence: Tuple[str, ...]
    parameters: Dict[str, Any]
    duration_ms: int
    outcome: str  # "success" | "failure"
    started_at: datetime
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def is_success(self) -> bool:
        return self.outcome == "success"


# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------

def _normalize_value(value: Any) -> Any:
    if isinstance(value, str):
        return value.strip().lower()
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_normalize_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in sorted(value.items())}
    return str(value)


def normalize_parameters(params: Dict[str, Any]) -> Dict[str, Any]:
    """Strip volatile keys, keep only significant ones, and sort for stability."""
    out: Dict[str, Any] = {}
    for key, value in sorted(params.items()):
        k = str(key).lower()
        if k in VOLATILE_PARAM_KEYS:
            continue
        if k not in SIGNIFICANT_PARAM_KEYS:
            # Keep unknown params only if they are scalar and short.
            if not isinstance(value, (str, int, float, bool)) or len(str(value)) > 64:
                continue
        out[k] = _normalize_value(value)
    return out


def build_task_signature(task_type: str, tool_chain: Sequence[str], params: Dict[str, Any]) -> str:
    """Stable, human-greppable signature: <task_type>:<tool1>-><tool2>[+hash]."""
    base = f"{task_type.strip().lower()}:{'->'.join(t.strip().lower() for t in tool_chain)}"
    payload = json.dumps(params, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]
    return f"{base}#{digest}" if params else base


def build_tags(task_type: str, tool_chain: Sequence[str], params: Dict[str, Any]) -> List[str]:
    tags = {f"type:{task_type.strip().lower()}", f"tools:{len(tool_chain)}"}
    for tool in tool_chain:
        tags.add(f"tool:{tool.strip().lower()}")
    for key in params:
        tags.add(f"param:{key}")
    return sorted(tags)


# --------------------------------------------------------------------------
# Run log replay
# --------------------------------------------------------------------------

def _parse_ts(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(tz=timezone.utc)


def _coerce_record(raw: Dict[str, Any]) -> Optional[RunRecord]:
    task_type = raw.get("task_type") or raw.get("type") or "unknown"
    tools = raw.get("tools") or raw.get("tool_sequence") or raw.get("tool_chain") or []
    if isinstance(tools, str):
        tools = [tools]
    params = raw.get("parameters") or raw.get("params") or {}
    if not isinstance(params, dict):
        params = {"value": params}
    duration = raw.get("duration_ms")
    if duration is None:
        duration = raw.get("duration")
        try:
            duration = int(float(duration) * 1000)
        except (TypeError, ValueError):
            duration = 0
    outcome_raw = str(raw.get("outcome") or raw.get("status") or "unknown").lower()
    outcome = "success" if outcome_raw in {"success", "ok", "passed", "done"} else "failure"
    return RunRecord(
        task_id=str(raw.get("task_id") or raw.get("id") or ""),
        task_type=str(task_type),
        tool_sequence=tuple(str(t) for t in tools),
        parameters=params,
        duration_ms=int(duration or 0),
        outcome=outcome,
        started_at=_parse_ts(raw.get("started_at") or raw.get("ts") or raw.get("timestamp")),
        raw=raw,
    )


def replay_run_log(path: Path = RUN_LOG_PATH, since: Optional[datetime] = None) -> Iterator[RunRecord]:
    """Yield every record in the run log, optionally filtered to `since`."""
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            rec = _coerce_record(raw)
            if rec is None:
                continue
            if since is not None and rec.started_at < since:
                continue
            yield rec


# --------------------------------------------------------------------------
# Aggregation + upsert
# --------------------------------------------------------------------------

@dataclass
class Aggregate:
    task_signature: str
    task_type: str
    tool_chain: Tuple[str, ...]
    params: Dict[str, Any]
    total_duration_ms: int = 0
    count: int = 0
    success_count: int = 0
    failure_count: int = 0
    last_used: datetime = field(default_factory=lambda: datetime.now(tz=timezone.utc))


def aggregate(records: Iterable[RunRecord]) -> Dict[str, Aggregate]:
    buckets: Dict[str, Aggregate] = {}
    for rec in records:
        params = normalize_parameters(rec.parameters)
        sig = build_task_signature(rec.task_type, rec.tool_sequence, params)
        agg = buckets.get(sig)
        if agg is None:
            agg = Aggregate(
                task_signature=sig,
                task_type=rec.task_type.strip().lower(),
                tool_chain=rec.tool_sequence,
                params=params,
                last_used=rec.started_at,
            )
            buckets[sig] = agg
        agg.total_duration_ms += rec.duration_ms
        agg.count += 1
