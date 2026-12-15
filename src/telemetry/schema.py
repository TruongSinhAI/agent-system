from __future__ import annotations

"""Versioned telemetry record schema and ingest helpers.

TelemetryV1 is the canonical on-disk shape for task telemetry.  Every field is
declared explicitly so that legacy logs (which predate several of these fields)
can be backfilled deterministically instead of being silently dropped.

Public surface:
    TelemetryV1        -- record schema (required + optional fields)
    SCHEMA_VERSION     -- wire version stamped on every serialized record
    migrate(record)    -- backfill legacy records with nulls for missing fields
    validate(record)   -- raise TelemetryValidationError on malformed records
    serialize(record)  -- dict -> JSON-serializable dict
    deserialize(blob)  -- JSON-serializable dict -> TelemetryV1
    ingest(blob)       -- migrate + validate; returns (record, quarantine_reason)
"""

import json
from dataclasses import dataclass, field, fields, asdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = "telemetry.v1"

# Fields that must be present (possibly as None) on every TelemetryV1 record.
REQUIRED_FIELDS: Tuple[str, ...] = (
    "task_id",
    "task_type",
    "started_at",
    "ended_at",
    "duration_ms",
    "attempts",
    "tokens_in",
    "tokens_out",
    "model",
    "finish_reason",
    "kb_hits",
    "kb_entry_ids",
    "error_class",
)

# Fields that are legitimately nullable; anything else must be non-null.
NULLABLE_FIELDS: frozenset = frozenset(
    {
        "ended_at",
        "duration_ms",
        "model",
        "finish_reason",
        "kb_hits",
        "kb_entry_ids",
        "error_class",
    }
)

# Type expectations used by validate().
_FIELD_TYPES: Dict[str, Tuple[type, ...]] = {
    "task_id": (str,),
    "task_type": (str,),
    "started_at": (str, int, float),
    "ended_at": (str, int, float, type(None)),
    "duration_ms": (int, float, type(None)),
    "attempts": (int, type(None)),
    "tokens_in": (int, type(None)),
    "tokens_out": (int, type(None)),
    "model": (str, type(None)),
    "finish_reason": (str, type(None)),
    "kb_hits": (int, type(None)),
    "kb_entry_ids": (list, tuple, type(None)),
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
    ended_at: Optional[str] = None
    duration_ms: Optional[int] = None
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
    """Backfill a legacy log record with nulls for any missing field.

    Unknown keys are preserved under ``extra`` so that no information is lost
    during migration.
    """
    if not isinstance(record, dict):
        raise TelemetryValidationError("record is not a mapping")

    out: Dict[str, Any] = {}
    for name in REQUIRED_FIELDS:
        if name in record and record[name] is not None:
            out[name] = record[name]
        else:
            out[name] = None
    if out["kb_entry_ids"] is None:
        out["kb_entry_ids"] = []

    out["schema_version"] = record.get("schema_version", SCHEMA_VERSION)

    extra = {k: v for k, v in record.items() if k not in out}
    if extra:
        out["extra"] = extra
    return out


def validate(record: Dict[str, Any]) -> TelemetryV1:
    """Validate a (migrated) record and return a TelemetryV1 instance.

    Raises TelemetryValidationError listing the offending fields.
    """
    if not isinstance(record, dict):
        raise TelemetryValidationError("record is not a mapping")

    missing = [name for name in REQUIRED_FIELDS if name not in record]
    if missing:
        raise TelemetryValidationError(
            "missing required fields: %s" % ", ".join(missing), missing=missing
        )

    bad: List[str] = []
    for name in REQUIRED_FIELDS:
        value = record[name]
        expected = _FIELD_TYPES[name]
        if not isinstance(value, expected):
            bad.append(name)
            continue
        if name not in NULLABLE_FIELDS and value is None:
            bad.append(name)

    if bad:
        raise TelemetryValidationError(
            "invalid field types: %s" % ", ".join(bad), missing=bad
        )

    if record["duration_ms"] is not None and record["duration_ms"] < 0:
        raise TelemetryValidationError("duration_ms is negative", missing=["duration_ms"])
    if record["attempts"] is not None and record["attempts"] < 0:
        raise TelemetryValidationError("attempts is negative", missing=["attempts"])

    return TelemetryV1(**{name: record[name] for name in REQUIRED_FIELDS})


def serialize(record: TelemetryV1) -> Dict[str, Any]:
    """Convert a record to a JSON-serializable dict."""
    return record.to_dict()


def deserialize(blob: Dict[str, Any]) -> TelemetryV1:
    """Reconstruct a record from its serialized form, migrating first."""
    return validate(migrate(blob))


def ingest(blob: Dict[str, Any]) -> Tuple[Optional[TelemetryV1], Optional[str]]:
    """Ingest path: migrate, then validate.

    Returns ``(record, None)`` on success, or ``(None, reason)`` when the record
    is malformed and should be quarantined rather than silently dropped.
    """
    try:
        return deserialize(blob), None
    except TelemetryValidationError as exc:
        return None, exc.reason


# --------------------------------------------------------------------------
# Unit test: a synthetic 756-task day round-trips with zero field loss.
# --------------------------------------------------------------------------

def _synthetic_day(n: int = 756) -> List[Dict[str, Any]]:
    records = []
    for i in range(n):
        records.append(
            {
                "task_id": "task-%05d" % i,
                "task_type": "summarize" if i % 3 else "extract",
                "started_at": "2024-01-01T00:%02d:%02dZ" % (i // 60, i % 60),
                "ended_at": "2024-01-01T01:%02d:%02dZ" % (i // 60, i % 60),
                "duration_ms": 1000 + i,
                "attempts": 1 + (i % 4),
                "tokens_in": 120 * (i + 1),
                "tokens_out": 45 * (i + 1),
                "model": "model-a" if i % 2 else "model-b",
                "finish_reason": "stop" if i % 5 else "length",
                "kb_hits": i % 7,
                "kb_entry_ids": ["kb-%d" % (i + j) for j in range(i % 7)],
                "error_class": None if i % 11 else "timeout",
            }
        )
    return records


def test_756_task_day_round_trips_with_zero_field_loss() -> None:
    day = _synthetic_day(756)
    assert len(day) == 756

    round_tripped = [deserialize(json.loads(json.dumps(serialize(des