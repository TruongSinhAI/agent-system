"""Golden-trace regression harness.

Snapshots the top 15 highest-frequency *successful* ``task_signature`` values
from the knowledge base into ``tests/golden/*.json`` as expected tool sequences
and final outputs, then replays them under ``pytest -m golden``.

Usage
-----
    # (re)generate the snapshots -- also exposed as ``make golden``
    make golden
    pytest -m golden --update

    # replay in CI (daily + on every push)
    pytest -m golden

``make`` target
---------------
    golden:
        \tpytest -m golden --update

CI job
------
    golden-traces:
      runs-on: ubuntu-latest
      steps:
        - uses: actions/checkout@v4
        - uses: actions/setup-python@v5
          with: { python-version: "3.11" }
        - run: pip install -e .[dev]
        - run: pytest -m golden          # fails on any tool-order or
                                         # final-output mismatch
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

import pytest

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

TOP_N = 15  # snapshot the 15 most frequent successful signatures
STEP_COUNT_TOLERANCE = 0.30  # +30% over recorded baseline
TRACE_DIR = Path(__file__).parent / "golden"
KB_SOURCE = os.environ.get(
    "GOLDEN_KB_SOURCE",
    os.environ.get("KNOWLEDGE_BASE_PATH", "knowledge_base"),
)

# --------------------------------------------------------------------------- #
# Snapshot model
# --------------------------------------------------------------------------- #


@dataclass
class GoldenTrace:
    """A recorded (input -> tool sequence -> final output) trace."""

    task_signature: str
    frequency: int
    input: Dict[str, Any]
    tool_sequence: List[Dict[str, Any]]
    expected_final_output: Any
    baseline_step_count: int = field(init=False)

    def __post_init__(self) -> None:
        self.baseline_step_count = len(self.tool_sequence)

    # -- serialisation ---------------------------------------------------- #

    def to_json(self) -> Dict[str, Any]:
        return {
            "task_signature": self.task_signature,
            "frequency": self.frequency,
            "input": self.input,
            "tool_sequence": self.tool_sequence,
            "expected_final_output": self.expected_final_output,
            "baseline_step_count": self.baseline_step_count,
        }

    @classmethod
    def from_json(cls, raw: Dict[str, Any]) -> "GoldenTrace":
        trace = cls(
            task_signature=raw["task_signature"],
            frequency=int(raw.get("frequency", 0)),
            input=raw.get("input", {}),
            tool_sequence=list(raw.get("tool_sequence", [])),
            expected_final_output=raw.get("expected_final_output"),
        )
        recorded = raw.get("baseline_step_count")
        if recorded is not None:
            trace.baseline_step_count = int(recorded)
        return trace


# --------------------------------------------------------------------------- #
# Snapshot generation
# --------------------------------------------------------------------------- #


def _is_successful(record: Dict[str, Any]) -> bool:
    """Only signatures that completed successfully are eligible for snapshot."""
    if "success" in record:
        return bool(record["success"])
    status = record.get("status")
    return isinstance(status, str) and status.lower() in {"success", "succeeded", "ok"}


def _iter_signatures(kb_root: Path) -> Iterable[str]:
    """Yield every successful ``task_signature`` found in the knowledge base."""
    if not kb_root.exists():
        return
    for path in sorted(kb_root.rglob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for record in _walk_records(payload):
            if not _is_successful(record):
                continue
            sig = record.get("task_signature")
            if isinstance(sig, str) and sig.strip():
                yield sig.strip()


def _walk_records(payload: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(payload, dict):
        yield payload
        for value in payload.values():
            yield from _walk_records(value)
    elif isinstance(payload, list):
        for item in payload:
            yield from _walk_records(item)


def top_signatures(limit: int = TOP_N) -> List[tuple[str, int]]:
    counts = Counter(_iter_signatures(Path(KB_SOURCE)))
    return counts.most_common(limit)


def _slug(signature: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", signature).strip("-")[:80] or "trace"


def _record_trace(signature: str, frequency: int) -> GoldenTrace:
    """Replay a signature through the agent and capture its trace."""
    from agent.replay import replay_signature  # local import: heavy deps

    result = replay_signature(signature)
    return GoldenTrace(
        task_signature=signature,
        frequency=frequency,
        input=result["input"],
        tool_sequence=result["tool_sequence"],
        expected_final_output=result["final_output"],
    )


def write_snapshots(update: bool = True, limit: int = TOP_N) -> List[Path]:
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    for signature, frequency in top_signatures(limit):
        path = TRACE_DIR / f"{_slug(signature)}.json"
        if path.exists() and not update:
            written.append(path)
            continue
        written.append(path)
        path.write_text(
            json.dumps(_record_trace(signature, frequency).to_json(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
    return written


# --------------------------------------------------------------------------- #
# Replay + assertions
# --------------------------------------------------------------------------- #


def _load_traces() -> List[GoldenTrace]:
    traces = []
    for path in sorted(TRACE_DIR.glob("*.json")):
        traces.append(GoldenTrace.from_json(json.loads(path.read_text(encoding="utf-8"))))
    return traces


def _assert_tool_sequence(actual: Sequence[Dict[str, Any]], expected: Sequence[Dict[str, Any]]) -> None:
    if len(actual) != len(expected):
        pytest.fail(
            f"tool sequence diverged: expected {len(expected)} steps, got {len(actual)}"
        )
    for i, (a, e) in enumerate(zip(actual, expected)):
        if a.get("tool") != e.get("tool"):
           