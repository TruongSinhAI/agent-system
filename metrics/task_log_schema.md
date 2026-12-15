```python
"""Task log schema, validation, and nightly metrics rollup.

The task log is an append-only JSONL file. Each line is one structured
telemetry record (no longer a binary success/failure bit).

Schema
------
task_id                str    required  unique id of the task execution
ts                     str    required  ISO-8601 timestamp (UTC)
task_class             str    required  coarse workload bucket, e.g. "retrieval"
status                 str    required  one of: ok | error | timeout | aborted
duration_ms            int    required  wall-clock duration in milliseconds
tokens_in              int    required  prompt tokens consumed
tokens_out             int    required  completion tokens produced
tool_calls             int    required  number of tool invocations
retries                int    required  number of retry attempts
cost_usd               float  required  estimated cost in USD
quality_score          float  required  [0.0, 1.0] evaluation score
knowledge_ids_injected list   required  ids of injected knowledge fragments
near_miss_flags        list   required  near-miss markers, e.g. "low_citation"

Records missing any required field, carrying unknown fields, or violating
type/range constraints are rejected by `validate_record`.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

TASK_LOG_PATH = Path("logs/task_log.jsonl")
METRICS_DIR = Path("metrics")
DAILY_ROLLUP_PATH = METRICS_DIR / "daily_rollup.json"

REQUIRED_FIELDS: tuple[str, ...] = (
    "task_id",
    "ts",
    "task_class",
    "status",
    "duration_ms",
    "tokens_in",
    "tokens_out",
    "tool_calls",
    "retries",
    "cost_usd",
    "quality_score",
    "knowledge_ids_injected",
    "near_miss_flags",
)

ALLOWED_STATUSES: frozenset[str] = frozenset({"ok", "error", "timeout", "aborted"})
SUCCESS_STATUS: str = "ok"

STRING_FIELDS: frozenset[str] = frozenset({"task_id", "ts", "task_class", "status"})
INT_FIELDS: frozenset[str] = frozenset(
    {"duration_ms", "tokens_in", "tokens_out", "tool_calls", "retries"}
)
FLOAT_FIELDS: frozenset[str] = frozenset({"cost_usd", "quality_score"})
LIST_FIELDS: frozenset[str] = frozenset({"knowledge_ids_injected", "near_miss_flags"})


class TaskLogValidationError(ValueError):
    """Raised when a log record fails schema validation."""


@dataclass(slots=True)
class TaskLogRecord:
    task_id: str
    ts: str
    task_class: str
    status: str
    duration_ms: int
    tokens_in: int
    tokens_out: int
    tool_calls: int
    retries: int
    cost_usd: float
    quality_score: float
    knowledge_ids_injected: list[str] = field(default_factory=list)
    near_miss_flags: list[str] = field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        return self.status == SUCCESS_STATUS

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)


def _require(record: Mapping[str, Any]) -> None:
    missing = [name for name in REQUIRED_FIELDS if record.get(name) is None]
    if missing:
        raise TaskLogValidationError(
            f"log record missing required field(s): {', '.join(missing)}"
        )


def _check_unknown(record: Mapping[str, Any]) -> None:
    unknown = sorted(set(record) - set(REQUIRED_FIELDS))
    if unknown:
        raise TaskLogValidationError(f"unknown field(s) in log record: {', '.join(unknown)}")


def _check_types(record: Mapping[str, Any]) -> None:
    for name in STRING_FIELDS:
        if not isinstance(record[name], str) or not record[name].strip():
            raise TaskLogValidationError(f"field '{name}' must be a non-empty string")

    for name in INT_FIELDS:
        value = record[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise TaskLogValidationError(f"field '{name}' must be a non-negative integer")

    for name in FLOAT_FIELDS:
        value = record[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TaskLogValidationError(f"field '{name}' must be a number")

    for name in LIST_FIELDS:
        value = record[name]
        if not isinstance(value, (list, tuple)) or not all(
            isinstance(item, str) for item in value
        ):
            raise TaskLogValidationError(f"field '{name}' must be a list of strings")


def _check_ranges(record: Mapping[str, Any]) -> None:
    if record["status"] not in ALLOWED_STATUSES:
        raise TaskLogValidationError(
            f"field 'status' must be one of {sorted(ALLOWED_STATUSES)}"
        )
    if not 0.0 <= float(record["quality_score"]) <= 1.0:
        raise TaskLogValidationError("field 'quality_score' must be in [0.0, 1.0]")
    if float(record["cost_usd"]) < 0.0:
        raise TaskLogValidationError("field 'cost_usd' must be >= 0.0")


def _check_timestamp(record: Mapping[str, Any]) -> None:
    raw = record["ts"]
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TaskLogValidationError(f"field 'ts' is not ISO-8601: {raw!r}") from exc
    if parsed.tzinfo is None:
        raise TaskLogValidationError("field 'ts' must be timezone-aware (UTC)")
    record["ts"] = parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_record(record: Any) -> TaskLogRecord:
    """Validate a raw mapping and return a typed record.

    Rejects any record missing a required field.
    """
    if not isinstance(record, Mapping):
        raise TaskLogValidationError("log record must be a JSON object")

    candidate: dict[str, Any] = dict(record)
    _require(candidate)
    _check_unknown(candidate)
    _check_types(candidate)
    _check_ranges(candidate)
    _check_timestamp(candidate)

    candidate["knowledge_ids_injected"] = list(candidate["knowledge_ids_injected"])
    candidate["near_miss_flags"] = list(candidate["near_miss_flags"])
    candidate["cost_usd"] = float(candidate["cost_usd"])
    candidate["quality_score"] = float(candidate["quality_score"])
    return TaskLogRecord(**candidate)


def read_task_log(path: Path = TASK_LOG_PATH) -> tuple[TaskLogRecord, ...]:
    """Read and validate the task log; malformed lines are rejected loudly."""
    if not path.exists():
        return ()
    records: list[TaskLogRecord] = []
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(validate_record(json.loads(line)))
            except (json.JSONDecodeError, TaskLogValidationError