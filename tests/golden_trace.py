"""Golden-trace regression harness.

Snapshots the top 25 highest-frequency task signatures into
``tests/golden/traces/*.json`` (recorded tool sequences + expected outputs)
and replays them on every deploy via::

    pytest tests/golden -m golden

Each trace records the knowledge-base entry id it was derived from, so a
failing golden trace automatically links back to the KB entry that may have
caused the drift.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import pytest

TRACE_DIR = Path(__file__).parent / "traces"
TOP_N = 25
SCHEMA_VERSION = 1


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "args": self.args}


@dataclass(frozen=True)
class Trace:
    signature: str
    kb_entry_id: str
    tool_sequence: tuple[ToolCall, ...]
    expected_output: Any
    hit_count: int = 0
    last_seen: str | None = None
    notes: str = field(default="")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "signature": self.signature,
            "kb_entry_id": self.kb_entry_id,
            "hit_count": self.hit_count,
            "last_seen": self.last_seen,
            "notes": self.notes,
            "tool_sequence": [call.to_dict() for call in self.tool_sequence],
            "expected_output": self.expected_output,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Trace":
        return cls(
            signature=raw["signature"],
            kb_entry_id=raw["kb_entry_id"],
            hit_count=int(raw.get("hit_count", 0)),
            last_seen=raw.get("last_seen"),
            notes=raw.get("notes", ""),
            tool_sequence=tuple(
                ToolCall(name=c["name"], args=c.get("args", {}))
                for c in raw["tool_sequence"]
            ),
            expected_output=raw["expected_output"],
        )


def load_traces() -> list[Trace]:
    if not TRACE_DIR.exists():
        return []
    traces: list[Trace] = []
    for path in sorted(TRACE_DIR.glob("*.json")):
        traces.append(Trace.from_dict(json.loads(path.read_text())))
    return traces


def trace_path(trace: Trace) -> Path:
    return TRACE_DIR / f"{trace.signature}.json"


def write_trace(trace: Trace) -> Path:
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    path = trace_path(trace)
    path.write_text(json.dumps(trace.to_dict(), indent=2, sort_keys=True) + "\n")
    return path


def top_signatures(frequencies: Iterable[tuple[str, int]], n: int = TOP_N) -> list[str]:
    """Highest-frequency task signatures first; ties broken by signature."""
    return [sig for sig, _ in sorted(frequencies, key=lambda kv: (-kv[1], kv[0]))[:n]]


def snapshot(frequencies: Iterable[tuple[str, int]]) -> list[Path]:
    """(Re)write golden traces for the top 25 signatures."""
    written: list[Path] = []
    for sig in top_signatures(frequencies):
        existing = next((t for t in load_traces() if t.signature == sig), None)
        trace = existing or Trace(
            signature=sig,
            kb_entry_id=f"kb:{sig}",
            tool_sequence=(),
            expected_output=None,
        )
        written.append(write_trace(trace))
    return written


pytestmark = pytest.mark.golden


@pytest.mark.parametrize("trace", load_traces(), ids=lambda t: t.signature)
def test_golden_trace(trace: Trace, runner: Any) -> None:
    """Replay a recorded tool sequence and compare against the expected output."""
    result = runner.run(trace.tool_sequence)

    assert result.output == trace.expected_output, (
        f"golden trace {trace.signature!r} drifted; "
        f"derived from KB entry {trace.kb_entry_id} "
        f"(see tests/golden/traces/{trace.signature}.json)"
    )


def test_top_25_traces_are_recorded(runner: Any) -> None:
    """The snapshot must cover the top 25 signatures, each linked to a KB entry."""
    signatures = top_signatures(runner.frequencies())
    recorded = {t.signature for t in load_traces()}

    missing = [sig for sig in signatures if sig not in recorded]
    assert not missing, f"missing golden traces for: {missing}"

    for trace in load_traces():
        assert trace.kb_entry_id, f"{trace.signature} has no KB entry linkage"