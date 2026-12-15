"""Silent-failure detector.

Runs hourly over the trailing 24h window of traces and flags five classes of
silent failure:

  1. ``retry``            -- tasks with ``attempts > 1``
  2. ``latency_spike``    -- task latency > 3x the rolling median for its
                             ``task_signature``
  3. ``tool_loop``        -- the same tool called > 5 times within one trace
  4. ``empty_success``    -- a step reported ``success`` but produced an empty
                             output payload
  5. ``automation_candidate`` -- a ``task_signature`` recurring > 10x/day

Findings are appended to ``data/anomalies.jsonl`` (one JSON object per line,
deduplicated by ``fingerprint`` within the run) and exposed to the dashboard
via ``load_findings`` / ``dashboard_payload``.
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

WINDOW_HOURS = 24
RETRY_ATTEMPT_THRESHOLD = 1
LATENCY_MULTIPLIER = 3.0
TOOL_REPEAT_THRESHOLD = 5
AUTOMATION_MIN_PER_DAY = 10

ANOMALIES_PATH = Path(os.environ.get("ANOMALIES_PATH", "data/anomalies.jsonl"))
TRACES_PATH = Path(os.environ.get("TRACES_PATH", "data/traces.jsonl"))

SEVERITY = {
    "retry": "low",
    "latency_spike": "medium",
    "tool_loop": "high",
    "empty_success": "high",
    "automation_candidate": "low",
}


@dataclass
class Finding:
    kind: str
    fingerprint: str
    severity: str
    detail: dict[str, Any]
    detected_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_json(self) -> str:
        return json.dumps(
            {
                "kind": self.kind,
                "fingerprint": self.fingerprint,
                "severity": self.severity,
                "detected_at": self.detected_at,
                "detail": self.detail,
            },
            sort_keys=True,
        )


def _fp(*parts: Any) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iter_traces(path: Path = TRACES_PATH) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue


def in_window(trace: Mapping[str, Any], start: datetime) -> bool:
    ts = _parse_ts(trace.get("ts") or trace.get("timestamp"))
    return ts is not None and ts >= start


def _is_empty(output: Any) -> bool:
    if output is None:
        return True
    if isinstance(output, str):
        return output.strip() == ""
    if isinstance(output, (list, tuple, dict, set)):
        return len(output) == 0
    return False


def detect_retries(trace: Mapping[str, Any]) -> list[Finding]:
    attempts = trace.get("attempts")
    if not isinstance(attempts, int) or attempts <= RETRY_ATTEMPT_THRESHOLD:
        return []
    tid = trace.get("trace_id")
    return [
        Finding(
            kind="retry",
            fingerprint=_fp("retry", tid, attempts),
            severity=SEVERITY["retry"],
            detail={
                "trace_id": tid,
                "task_signature": trace.get("task_signature"),
                "attempts": attempts,
            },
        )
    ]


def detect_tool_loops(trace: Mapping[str, Any]) -> list[Finding]:
    calls = Counter()
    for step in trace.get("steps") or []:
        tool = step.get("tool") or step.get("tool_name")
        if tool:
            calls[str(tool)] += 1
    out: list[Finding] = []
    for tool, count in calls.items():
        if count > TOOL_REPEAT_THRESHOLD:
            out.append(
                Finding(
                    kind="tool_loop",
                    fingerprint=_fp("tool_loop", trace.get("trace_id"), tool),
                    severity=SEVERITY["tool_loop"],
                    detail={
                        "trace_id": trace.get("trace_id"),
                        "tool": tool,
                        "calls": count,
                        "threshold": TOOL_REPEAT_THRESHOLD,
                    },
                )
            )
    return out


def detect_empty_success(trace: Mapping[str, Any]) -> list[Finding]:
    out: list[Finding] = []
    for idx, step in enumerate(trace.get("steps") or []):
        if step.get("status") != "success" and step.get("ok") is not True:
            continue
        if _is_empty(step.get("output")):
            out.append(
                Finding(
                    kind="empty_success",
                    fingerprint=_fp("empty_success", trace.get("trace_id"), idx),
                    severity=SEVERITY["empty_success"],
                    detail={
                        "trace_id": trace.get("trace_id"),
                        "step_index": idx,
                        "tool": step.get("tool") or step.get("tool_name"),
                    },
                )
            )
    return out


def detect_latency_spikes(
    traces: Sequence[Mapping[str, Any]],
) -> list[Finding]:
    """Flag latencies above 3x the rolling median of the same task_signature."""
    by_signature: dict[str, list[tuple[datetime, float, Any]]] = defaultdict(list)
    for trace in traces:
        sig = trace.get("task_signature")
        lat = trace.get("latency_ms") or trace.get("duration_ms")
        ts = _parse_ts(trace.get("ts") or trace.get("timestamp"))
        if sig and isinstance(lat, (int, float)) and ts is not None:
            by_signature[str(sig)].append((ts, float(lat), trace.get("trace_id")))

    out: list[Finding] = []
    for sig, samples in by_signature.items():
        samples.sort(key=lambda s: s[0])
        for i, (ts, lat, tid) in enumerate(samples):
            prior = [s[1] for s in samples[max(0, i - 20) : i]]
            if len(prior) < 5:
                continue
            median = statistics.median(prior)
            if median > 0 and lat > LATENCY_MULTIPLIER * median:
                out.append(
                    Finding(
                        kind="latency_spike",
                        fingerprint=_fp("latency_spike", tid, sig),
                        severity=SEVERITY["latency_spike"],
                        detail={
                            "trace_id": tid,
                            "task_signature": sig,
                            "latency_ms": lat,
                            "rolling_median_ms": round(median, 2),
                            "ratio": round(lat / median, 2),
                            "sample_size": len(prior),
                        },
                    )
                )
    return out


def detect_automation_candidates(
    traces: Sequence[Mapping[str, Any]],
) -> list[Finding]:
    counts: Counter[str] = Counter()
    examples: dict[str, Any] = {}
    for trace in traces:
        sig = trace.get("task_signature")
        if not sig:
            continue
        sig = str(sig)
        counts