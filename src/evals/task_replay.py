"""Golden-set regression harness for the `improve` CLI.

Adds:

    improve replay --set golden --limit 50
    improve replay --set golden --limit 50 --gate

Behaviour:

1. Snapshot the last N successful tasks into ``evals/golden/`` as fixtures of
   the shape ``{input, expected_outcome_assertions, tool_call_trace}``.
2. Re-execute every fixture against the *current* prompt / model / tool
   configuration inside a sandbox.
3. Diff the freshly recorded trace against the recorded trace and re-run the
   outcome assertions.
4. Emit a pass/fail report plus a drift score (normalised trace edit distance)
   to ``evals/reports/``.

``--gate`` turns the run into a CI check: it fails when the golden-set pass
rate drops below the configured threshold (default 95%) or when any prompt,
tool, or model change is detected against the recorded baseline.
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import hashlib
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_LIMIT = 50
DEFAULT_GOLDEN_SET = "golden"
DEFAULT_PASS_RATE_GATE = 0.95
DEFAULT_DRIFT_GATE = 0.20
EVALS_DIR = Path(os.environ.get("IMPROVE_EVALS_DIR", "evals"))
GOLDEN_DIR = EVALS_DIR / "golden"
REPORTS_DIR = EVALS_DIR / "reports"
TASK_LOG = EVALS_DIR / ".task_log.jsonl"
BASELINE_FILE = EVALS_DIR / ".baseline.json"

SCHEMA_VERSION = "1.0"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ToolCall:
    """A single recorded tool invocation."""

    name: str
    arguments: Mapping[str, Any]
    result_digest: str = ""

    def to_json(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "arguments": dict(self.arguments),
            "result_digest": self.result_digest,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "ToolCall":
        return cls(
            name=str(raw.get("name", "")),
            arguments=dict(raw.get("arguments", {}) or {}),
            result_digest=str(raw.get("result_digest", "")),
        )

    def canonical(self) -> str:
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))


@dataclass
class OutcomeAssertion:
    """A single expectation about a task's final outcome."""

    kind: str  # "contains" | "not_contains" | "regex" | "json_path" | "exit_code" | "custom"
    target: str = ""
    value: Any = None

    def to_json(self) -> Dict[str, Any]:
        return {"kind": self.kind, "target": self.target, "value": self.value}

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "OutcomeAssertion":
        if isinstance(raw, str):
            return cls(kind="contains", target="output", value=raw)
        return cls(
            kind=str(raw.get("kind", "contains")),
            target=str(raw.get("target", "output")),
            value=raw.get("value"),
        )


@dataclass
class Fixture:
    """One golden-set fixture: input + expectations + recorded trace."""

    fixture_id: str
    task_id: str
    created_at: str
    recorded_config: Mapping[str, Any]
    input: Mapping[str, Any]
    expected_outcome_assertions: List[OutcomeAssertion]
    tool_call_trace: List[ToolCall]
    expected_outcome: Mapping[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def to_json(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "fixture_id": self.fixture_id,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "recorded_config": dict(self.recorded_config),
            "input": dict(self.input),
            "expected_outcome_assertions": [
                a.to_json() for a in self.expected_outcome_assertions
            ],
            "expected_outcome": dict(self.expected_outcome),
            "tool_call_trace": [t.to_json() for t in self.tool_call_trace],
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "Fixture":
        return cls(
            fixture_id=str(raw["fixture_id"]),
            task_id=str(raw.get("task_id", "")),
            created_at=str(raw.get("created_at", "")),
            recorded_config=dict(raw.get("recorded_config", {}) or {}),
            input=dict(raw.get("input", {}) or {}),
            expected_outcome_assertions=[
                OutcomeAssertion.from_json(a)
                for a in raw.get("expected_outcome_assertions", []) or []
            ],
            tool_call_trace=[
                ToolCall.from_json(t) for t in raw.get("tool_call_trace", []) or []
            ],
            expected_outcome=dict(raw.get("expected_outcome", {}) or {}),
            schema_version=str(raw.get("schema_version", SCHEMA_VERSION)),
        )

    def config_fingerprint(self) -> str:
        return fingerprint_config(self.recorded_config)

    def path(self, root: Path = GOLDEN_DIR) -> Path:
        return root / f"{self.fixture_id}.json"

    def write(self, root: Path = GOLDEN_DIR) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        path = self.path(root)
        path.write_text(json.dumps(self.to_json(), indent=2, sort_keys=True) + "\n")
        return path


@dataclass
class ReplayResult:
    """Result of replaying one fixture."""

    fixture_id: str
    passed: bool
    drift_score: float
    assertion_results: List[Dict[str, Any]]
    trace_diff: List[str]
    error: Optional[str] = None
    duration_ms: int = 0
    observed_config: Optional[Mapping[str, Any]] = None

    def to_json(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class ReplayReport:
    """Aggregate report for a replay run."""

    set_name: str
    limit: int
    total: int
    passed: int
    failed: int
    errored: int
    pass_rate: float
    mean_drift: float
    max_drift: float
    config_changes: List[str]
    gate_threshold: float
    gate_passed: bool
    gate_reasons: List[str]
    results: List[ReplayResult]
    generated_at: str
    duration_ms: int

    def to_json(self) -> Dict[str, Any]:
        payload = dataclasses.asdict(self)
        return payload

    def summary(self) -> str:
        lines = [
            f"golden-set replay: {self.passed}/{self.total} passed "
            f"({self.pass_rate:.1%})",
            f"drift: mean={self.mean_drift:.4f} max={self.max_drift:.4f}",
        ]
        if self.config_changes:
            lines.append("config changes: " + ", ".join(self.config_changes))
        verdict = "PASS" if self.gate_passed else "FAIL"
        lines.append(f"gate: {verdict} (threshold {self.gate_threshold:.0%})")
        for reason in self.gate_reasons:
            lines.append(f"  - {reason}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def fingerprint_config(config: Mapping[str, Any]) -> str:
    """Stable hash over prompt / model / tool configuration."""
    blob = json.dumps(config, sort_keys