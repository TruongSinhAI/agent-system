"""Latent quality signals for agent task runs.

A saturated success-rate metric hides most of what matters: how often work had
to be redone, how slow the tail is, what it costs, and how many "wins" only
happened after a retry or a fallback. This module computes those signals and
publishes them as a daily JSON report, and exposes them through the
``--latent`` flag on the existing ``status``/``report`` command.

Usage
-----
    python latent_quality.py report --tasks runs.jsonl --latent
    python latent_quality.py status --tasks runs.jsonl --latent --out-dir reports
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

REPORT_DIR = "reports"
REPORT_PREFIX = "latent_quality_"

# Keys accepted for a single task record. Anything missing is treated as 0/None
# rather than raising, so partial telemetry still produces a report.
_ATTEMPT_KEYS = ("attempts", "attempt_count", "tries")
_RETRY_KEYS = ("retry_count", "retries", "n_retries")
_FALLBACK_KEYS = ("fallback", "used_fallback", "fell_back")
_SUCCESS_KEYS = ("success", "succeeded", "ok", "status")
_LATENCY_KEYS = ("latency_ms", "latency", "duration_ms", "elapsed_ms")
_TOKEN_KEYS = ("token_cost", "tokens", "tokens_used", "total_tokens")
_TOOL_CALL_KEYS = ("tool_calls", "tool_call_count", "n_tool_calls")
_TOOL_ERROR_KEYS = ("tool_errors", "tool_error_count", "non_fatal_tool_errors")
_RECOVERED_KEYS = ("recovered_errors", "recovered_tool_errors", "errors_recovered")
_ID_KEYS = ("id", "task_id", "name")


def _first(record: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return default


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_success(record: Mapping[str, Any]) -> bool:
    value = _first(record, _SUCCESS_KEYS, None)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "ok", "success", "succeeded", "pass", "passed"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _retry_count(record: Mapping[str, Any]) -> int:
    explicit = _first(record, _RETRY_KEYS, None)
    if explicit is not None:
        return max(0, _as_int(explicit))
    attempts = _first(record, _ATTEMPT_KEYS, None)
    if attempts is not None:
        return max(0, _as_int(attempts) - 1)
    return 0


def _percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile; 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * (pct / 100.0)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return float(ordered[low] * (1 - weight) + ordered[high] * weight)


def compute_latent_metrics(tasks: Iterable[Mapping[str, Any]]) -> dict:
    """Compute quality signals that a saturated success rate cannot show.

    Returns a dict with ``retry_count_per_task``,
    ``first_attempt_success_rate``, ``latency_p50_ms``/``latency_p95_ms``,
    ``token_cost_per_task``, ``cost_per_success``, ``tool_error_rate`` and
    ``near_miss_rate`` (tasks that succeeded only after a retry or a fallback).
    """
    records: List[Mapping[str, Any]] = [t for t in tasks if isinstance(t, Mapping)]

    total = len(records)
    retries: List[int] = []
    latencies: List[float] = []
    token_costs: List[float] = []
    tool_calls: List[int] = []
    tool_errors: List[int] = []
    recovered: List[int] = []

    successes = 0
    first_attempt_successes = 0
    near_misses = 0

    for record in records:
        retry = _retry_count(record)
        retries.append(retry)

        latency = _first(record, _LATENCY_KEYS, None)
        if latency is not None:
            latencies.append(_as_float(latency))

        token_cost = _first(record, _TOKEN_KEYS, None)
        if token_cost is not None:
            token_costs.append(_as_float(token_cost))

        tool_calls.append(_as_int(_first(record, _TOOL_CALL_KEYS, 0)))
        tool_errors.append(_as_int(_first(record, _TOOL_ERROR_KEYS, 0)))
        recovered.append(_as_int(_first(record, _RECOVERED_KEYS, 0)))

        succeeded = _is_success(record)
        if not succeeded:
            continue

        successes += 1
        used_fallback = bool(_first(record, _FALLBACK_KEYS, False))
        if retry == 0 and not used_fallback:
            first_attempt_successes += 1
        else:
            near_misses += 1

    total_tool_calls = sum(tool_calls)
    total_tool_errors = sum(tool_errors)
    total_tokens = sum(token_costs)

    return {
        "task_count": total,
        "success_count": successes,
        "failure_count": total - successes,
        "retry_count_per_task": round(sum(retries) / total, 4) if total else 0.0,
        "first_attempt_success_rate": round(first_attempt_successes / total, 4) if total else 0.0,
        "latency_p50_ms": round(_percentile(latencies, 50), 2),
        "latency_p95_ms": round(_percentile(latencies, 95), 2),
        "token_cost_per_task": round(total_tokens / total, 4) if total else 0.0,
        "cost_per_success": round(total_tokens / successes, 4) if successes else 0.0,
        "tool_error_rate": round(total_tool_errors / total_tool_calls, 4) if total_tool_calls else 0.0,
        "recovered_tool_error_rate": (
            round(sum(recovered) / total_tool_errors, 4) if total_tool_errors else 0.0
        ),
        "near_miss_rate": round(near_misses / total, 4) if total else 0.0,
        "near_miss_count": near_misses,
    }


def report_path(date: Optional[str] = None