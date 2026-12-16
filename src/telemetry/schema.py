from __future__ import annotations

"""Versioned telemetry record schema and ingest helpers.

TelemetryV1 is the canonical on-disk shape for task telemetry.  Every field is
declared explicitly so that legacy logs (which predate several of these fields)
can be backfilled deterministically instead of being silently dropped.

Public surface:
    TelemetryV1        -- record schema (required + optional fields)
    SCHEMA_VERSION     -- wire version stamped on every serialized record
    MIGRATION_VERSION  -- one-time backfill marker for pre-v1.1 records
    migrate(record)    -- backfill legacy records with defaults for missing fields
    migrate_batch(recs)-- run the one-time backfill over a stored log
    validate(record)   -- raise TelemetryValidationError on malformed records
    serialize(record)  -- dict -> JSON-serializable dict
    deserialize(blob)  -- JSON-serializable dict -> TelemetryV1
    ingest(blob)       -- migrate + validate; returns (record, quarantine_reason)
    record_telemetry() -- the task-runner boundary that populates the new fields
"""

import json
from dataclasses import dataclass, field, fields, asdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = "telemetry.v1"

# Bumped when REQUIRED_FIELDS grows; records stamped with an older version are
# backfilled by migrate() exactly once.
MIGRATION_VERSION = "telemetry.v1.1"

# Fields that must be present (possibly as None) on every TelemetryV1 record.
REQUIRED_FIELDS: Tuple[str, ...] = (
    "task_id",
    "task_type",
    "started_at",
    "ended_at",
    "duration_ms",
    "token_cost",
    "attempts",
    "tokens_in",
    "tokens_out",
    "model",
    "finish_reason",
    "kb_hits",
    "kb_entry_ids",
    "kb_hit",
    "retry_count",
    "error_class",
)

# Fields that are legitimately nullable; anything else must be non-null.
NULLABLE_FIELDS: frozenset = frozenset(
    {
        "ended_at",
        "model",
        "finish_reason",
        "kb_hits",
        "kb_entry_ids",
        "error_class",
    }
)

# Backfill values applied by migrate() to records that predate MIGRATION_VERSION.
# retry_count and kb_hit did not exist in the old wire format, so historical
# queries keep working instead of exploding on KeyError.
MIGRATION_DEFAULTS: Dict[str, Any] = {
    "retry_count": 0,
    "kb_hit": False,
    "token_cost": 0,
    "kb_entry_ids": [],
}

# Type expectations used by validate().
_FIELD_TYPES: Dict[str, Tuple[type, ...]] = {
    "task_id": (str,),
    "task_type": (str,),
    "started_at": (str, int, float),
    "ended_at": (str, int, float, type(None)),
    "duration_ms": (int, float, type(None)),
    "token_cost": (int,),
    "attempts": (int, type(None)),
    "tokens_in": (int, type(None)),
    "tokens_out": (int, type(None)),
    "model": (str, type(None)),
    "finish_reason": (str, type(None)),
    "kb_hits": (int, type(None)),
    "kb_entry_ids": (list, tuple, type(None)),
    "kb_hit": (bool,),
    "retry_count": (int,),
    "error_class": (str, type(None)),
}


class TelemetryValidationError(ValueError):
    """Raised when a record cannot be represented as a valid TelemetryV1."""

    def __init__(self, reason: str, missing: Iterable[str] = ()) -> None:
        self.reason = reason
        self.missing = tuple(missing)
        super().__init__(reason)


@dataclass
class TelemetryV1:
    """One telemetry record for one task execution."""

    task_id: str
    task_type: str
    started_at: str
    duration_ms: int
    token_cost: int
    ended_at: Optional[str] = None
    retry_count: int = 0
    kb_hit: bool = False
    attempts: Optional[int] = None
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    model: Optional[str] = None
    finish_reason: Optional[str] = None
    kb_hits: Optional[int] = None
    kb_entry_ids: List[str] = field(default_factory=list)
    error_class: Optional[str] = None
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["schema_version"] = self.schema_version
        return payload


def migrate(record: Dict[str, Any]) -> Dict[str, Any]:
    """Backfill a legacy log record with defaults for any missing field.

    ``retry_count`` and ``kb_hit`` are backfilled to ``0`` / ``False`` so that
    historical queries over pre-migration logs keep working.  Unknown keys are
    preserved under ``extra`` so that no information is lost during migration.
    """
    if not isinstance(record, dict):
        raise TelemetryValidationError("record is not a mapping")

    out: Dict[str, Any] = {}
    for name in REQUIRED_FIELDS:
        if name in record and record[name] is not None:
            out[name] = record[name]
        elif name in MIGRATION_DEFAULTS:
            out[name] = MIGRATION_DEFAULTS[name]
        else:
            out[name] = None

    out["schema_version"] = record.get("schema_version", SCHEMA_VERSION)

    extra = {k: v for k, v in record.items() if k not in out}
    if extra:
        out["extra"] = extra
    return out


def migrate_batch(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One-time backfill over a stored log; safe to re-run (idempotent)."""
    return [m