"""Golden-trace regression runner for the `kb` CLI.

Implements `kb replay --last-n 50`:

  * samples the N (default 50) most recent **successful** traces from the KB,
  * pins them as golden traces under `knowledge/golden/<signature>.json` so the
    suite is stable over time instead of drifting with traffic,
  * re-executes each golden trace in a sandbox against the *current*
    prompt / rule / model configuration,
  * diffs the re-executed outcome against the stored KB entry:
        - identical tool sequence,
        - identical validation result,
        - latency within 1.5x of the recorded average,
  * prints a pass/fail table grouped by `task_class`,
  * writes `knowledge/regression_report.json`,
  * fails the run (exit code 1) when any `task_class` regresses on more than
    one trace.

Wired to run nightly (cron/systemd timer) and on any change to prompt
templates or `config/rules.yaml` (pre-commit / CI hook).
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import difflib
import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

# --------------------------------------------------------------------------
# Paths / constants
# --------------------------------------------------------------------------

REPO_ROOT = Path(os.environ.get("KB_ROOT", Path(__file__).resolve().parent.parent))
KB_DIR = REPO_ROOT / "knowledge"
GOLDEN_DIR = KB_DIR / "golden"
TRACES_DB = KB_DIR / "traces.jsonl"
REGRESSION_REPORT = KB_DIR / "regression_report.json"
RULES_CONFIG = REPO_ROOT / "config" / "rules.yaml"
PROMPT_TEMPLATES_DIR = REPO_ROOT / "prompts"

DEFAULT_LAST_N = 50
LATENCY_TOLERANCE = 1.5          # re-executed latency may be at most 1.5x recorded avg
MAX_REGRESSIONS_PER_CLASS = 1    # >1 trace regressed in a task_class => fail
SANDBOX_TIMEOUT_S = 120
SANDBOX_ENV = {"KB_SANDBOX": "1", "KB_DISABLE_TELEMETRY": "1"}

# Files whose modification invalidates the golden suite baseline.
WATCHED_GLOBS = ("prompts/*.j2", "prompts/*.md", "prompts/*.txt", "config/rules.yaml")


# --------------------------------------------------------------------------
# Trace model
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "args": self.args}

    @staticmethod
    def from_json(obj: dict[str, Any]) -> "ToolCall":
        return ToolCall(name=obj["name"], args=obj.get("args", {}))


@dataclass
class Trace:
    trace_id: str
    task_class: str
    prompt_template: str
    model: str
    rules_version: str
    tool_sequence: list[ToolCall]
    validation_result: str          # "pass" | "fail" | "error"
    avg_latency_ms: float
    recorded_at: str
    ok: bool = True
    meta: dict[str, Any] = field(default_factory=dict)

    # -- serialisation ---------------------------------------------------
    def to_json(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "task_class": self.task_class,
            "prompt_template": self.prompt_template,
            "model": self.model,
            "rules_version": self.rules_version,
            "tool_sequence": [t.to_json() for t in self.tool_sequence],
            "validation_result": self.validation_result,
            "avg_latency_ms": self.avg_latency_ms,
            "recorded_at": self.recorded_at,
            "ok": self.ok,
            "meta": self.meta,
        }

    @staticmethod
    def from_json(obj: dict[str, Any]) -> "Trace":
        return Trace(
            trace_id=obj["trace_id"],
            task_class=obj["task_class"],
            prompt_template=obj["prompt_template"],
            model=obj["model"],
            rules_version=obj["rules_version"],
            tool_sequence=[ToolCall.from_json(t) for t in obj.get("tool_sequence", [])],
            validation_result=obj["validation_result"],
            avg_latency_ms=float(obj["avg_latency_ms"]),
            recorded_at=obj["recorded_at"],
            ok=bool(obj.get("ok", True)),
            meta=obj.get("meta", {}),
        )

    # -- identity --------------------------------------------------------
    def signature(self) -> str:
        """Stable content signature used for the golden filename.

        The signature deliberately excludes timestamps and latency so that the
        same logical trace always maps to the same golden file, keeping the
        suite stable over time.
        """
        payload = json.dumps(
            {
                "task_class": self.task_class,
                "prompt_template": self.prompt_template,
                "model": self.model,
                "tool_sequence": [t.to_json() for t in self.tool_sequence],
                "validation_result": self.validation_result,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# Trace store
# --------------------------------------------------------------------------

def load_traces(path: Path = TRACES_DB) -> list[Trace]:
    if not path.exists():
        return []
    out: list[Trace] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(Trace.from_json(json.loads(line)))
            except (json.JSONDecodeError, KeyError):
                continue
    return out


def sample_recent_successful(traces: Sequence[Trace], n: int) -> list[Trace]:
    """N most recent successful traces, newest first, deduped by signature."""
    seen: set[str] = set()
    picked: list[Trace] = []
    for tr in sorted(traces, key=lambda t: t.recorded_at, reverse=True):
        if not tr.ok:
            continue
        sig = tr.signature()
        if sig in seen:
            continue
        seen.add(sig)
        picked.append(tr)
        if len(picked) >= n:
            break
    return picked


def store_golden(traces: Sequence[Trace], golden_dir: Path = GOLDEN_DIR) -> list[Path]:
    """Persist the sampled traces as golden fixtures (idempotent)."""
    golden_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for tr in traces:
        p = golden_dir / f"{tr.signature()}.json"
        p.write_text(json.dumps(tr.to_json(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        written.append(p)
    return written


def load_golden(golden_dir: Path = GOLDEN_DIR) -> list[Trace]:
    if not golden_dir.exists():
        return []
    out: list[Trace] = []
    for p in sorted(gold