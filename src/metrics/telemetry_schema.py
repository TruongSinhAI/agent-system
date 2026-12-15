```python
"""Task telemetry record: structured schema, write validation, and 7-day backfill migration.

Replaces the previous binary pass/fail telemetry record.

Record shape:
    {
      "task_id": str,
      "ts": int,                    # epoch millis, UTC
      "task_type": str,             # required
      "agent_id": str,
      "tool_calls": [dict],         # [{name, args_hash, ok, ms}]
      "tokens_in": int,
      "tokens_out": int,
      "cost_usd": float,
      "latency_ms": int,            # required
      "p95_latency_ms": int,
      "retry_count": int,
      "self_correction_count": int,
      "fallback_used": bool,
      "human_intervention": bool,
      "near_miss": bool,
      "trace_ref": str | None,
    }

Invariant: every persisted run is analysable. A write missing `task_type` or
`latency_ms` is rejected outright rather than stored in a degraded form.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

SCHEMA_VERSION = 2
BACKFILL_WINDOW_DAYS = 7

# ---------------------------------------------------------------------------
# Field contract
# ---------------------------------------------------------------------------

REQUIRED_FIELDS: Sequence[str] = ("task_id", "ts", "task_type", "latency_ms")

OPTIONAL_FIELDS: Dict[str, type] = {
    "agent_id": str,
    "tool_calls": list,
    "tokens_in": int,
    "tokens_out": int,
    "cost_usd": (int, float),
    "p95_latency_ms": int,
    "retry_count": int,
    "self_correction_count": int,
    "fallback_used": bool,
    "human_intervention": bool,
    "near_miss": bool,
    "trace_ref": (str, type(None)),
}

ALL_FIELDS: Sequence[str] = tuple(REQUIRED_FIELDS) + tuple(OPTIONAL_FIELDS)

DEFAULTS: Dict[str, Any] = {
    "agent_id": "",
    "tool_calls": [],
    "tokens_in": 0,
    "tokens_out": 0,
    "cost_usd": 0.0,
    "p95_latency_ms": 0,
    "retry_count": 0,
    "self_correction_count": 0,
    "fallback_used": False,
    "human_intervention": False,
    "near_miss": False,
    "trace_ref": None,
}


class TelemetryWriteError(ValueError):
    """Raised when a telemetry record cannot be persisted under the v2 schema."""


def validate(record: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalise a telemetry record.

    Rejects any write missing a required field; in particular `task_type` and
    `latency_ms` are mandatory so that no future run is unanalysable.
    """
    if not isinstance(record, dict):
        raise TelemetryWriteError(f"telemetry record must be a dict, got {type(record).__name__}")

    missing = [f for f in REQUIRED_FIELDS if record.get(f) is None or record.get(f) == ""]
    if missing:
        raise TelemetryWriteError(
            f"telemetry record missing required field(s): {', '.join(missing)}"
        )

    if not isinstance(record["task_type"], str) or not record["task_type"].strip():
        raise TelemetryWriteError("task_type must be a non-empty string")

    latency = record["latency_ms"]
    if not isinstance(latency, int) or isinstance(latency, bool) or latency < 0:
        raise TelemetryWriteError("latency_ms must be a non-negative integer")

    unknown = sorted(set(record) - set(ALL_FIELDS))
    if unknown:
        raise TelemetryWriteError(f"unknown telemetry field(s): {', '.join(unknown)}")

    out: Dict[str, Any] = {
        "task_id": record["task_id"],
        "ts": int(record["ts"]),
        "task_type": record["task_type"].strip(),
        "latency_ms": latency,
    }
    for name, default in DEFAULTS.items():
        value = record.get(name, default)
        expected = OPTIONAL_FIELDS[name]
        if value is None:
            value = default
        elif not isinstance(value, expected):
            raise TelemetryWriteError(f"{name} must be of type {expected}")
        out[name] = value

    if out["p95_latency_ms"] < out["latency_ms"]:
        out["p95_latency_ms"] = out["latency_ms"]

    return out


def record(**kwargs: Any) -> Dict[str, Any]:
    """Convenience constructor: fills ts with now and validates."""
    kwargs.setdefault("ts", int(time.time() * 1000))
    return validate(kwargs)


# ---------------------------------------------------------------------------
# Migration: backfill last 7 days from raw logs
# ---------------------------------------------------------------------------

MIGRATION_NAME = "telemetry_v2_structured_record"

MIGRATION_SQL = """
-- telemetry_v2_structured_record
CREATE TABLE IF NOT EXISTS task_telemetry_v2 (
  task_id                 TEXT    NOT NULL,
  ts                      INTEGER NOT NULL,
  task_type               TEXT    NOT NULL,
  agent_id                TEXT    NOT NULL DEFAULT '',
  tool_calls              TEXT    NOT NULL DEFAULT '[]',
  tokens_in               INTEGER NOT NULL DEFAULT 0,
  tokens_out              INTEGER NOT NULL DEFAULT 0,
  cost_usd                REAL    NOT NULL DEFAULT 0,
  latency_ms              INTEGER NOT NULL,
  p95_latency_ms          INTEGER NOT NULL DEFAULT 0,
  retry_count             INTEGER NOT NULL DEFAULT 0,
  self_correction_count   INTEGER NOT NULL DEFAULT 0,
  fallback_used           INTEGER NOT NULL DEFAULT 0,
  human_intervention      INTEGER NOT NULL DEFAULT 0,
  near_miss               INTEGER NOT NULL DEFAULT 0,
  trace_ref               TEXT,
  PRIMARY KEY (task_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_telemetry_v2_ts ON task_telemetry_v2 (ts);
CREATE INDEX IF NOT EXISTS idx_telemetry_v2_type ON task_telemetry_v2 (task_type, ts);

-- Writes missing task_type or latency_ms are rejected at the constraint level.
ALTER TABLE task_telemetry_v2 ADD COLUMN _guard CHECK (
  task_type IS NOT NULL AND TRIM(task_type) <> '' AND latency_ms IS NOT NULL AND latency_ms >= 0
);
"""


def _raw_log_window(now_ms: Optional[int] = None) -> Dict[str, int]:
    now_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    return {
        "from_ms": now_ms - BACKFILL_WINDOW_DAYS * 24 * 60 * 60 * 1000,
        "to_ms": now_ms,
    }


def _coerce_raw(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Map a legacy raw log line onto the v2 record, or None if unmappable."""
    task_type = raw.get("task_type") or raw.get("kind") or raw.get("op")
    latency = raw.get("latency_ms") or raw.get("duration_ms") or raw.get("elapsed_ms")
    if not task_type or latency is None:
        # Unanalysable raw line: skip rather than store a half-populated record.
        return None
    return {
        "task_id": raw.get("task_id") or raw.get("id"),
        "ts": raw.get("ts") or