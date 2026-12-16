#!/usr/bin/env python3
"""golden — golden-trace regression runner.

`golden promote --task-id <id>`
    Freeze a successful task's input, expected tool sequence, and expected
    output schema into tests/golden/<task-id>.json.

`golden run`
    Replay every frozen trace against the current prompt / model / tool-schema
    versions and diff the results. Exits non-zero on drift.

CI: run `golden run` on every prompt or tool-schema change (see .github/workflows
snippet in the repo README, and the `--fail-on` / exit-code contract below).

Exit codes:
    0  no drift
    1  drift detected (or traces missing / unplayable)
    2  usage or configuration error
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

GOLDEN_DIR = Path(os.environ.get("GOLDEN_DIR", "tests/golden"))
TRACE_SUFFIX = ".trace.json"
RUNNER = os.environ.get("GOLDEN_RUNNER", "agent.run_task")  # module:callable
VERSIONS_CMD = os.environ.get("GOLDEN_VERSIONS", "agent.versions")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _stable(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _sha(obj: Any) -> str:
    return hashlib.sha256(_stable(obj).encode()).hexdigest()[:16]


def _load_module_callable(dotted: str) -> Callable[..., Any]:
    mod, _, name = dotted.partition(":")
    if not name and "." in mod:
        mod, _, name = mod.rsplit(".", 1)
    import importlib

    return getattr(importlib.import_module(mod), name)


def current_versions() -> dict[str, str]:
    """Snapshot the versions a replay is sensitive to."""
    fn = _load_module_callable(VERSIONS_CMD)
    v = dict(fn())
    v.setdefault("prompt", _sha(v.get("prompt_text", "")))
    v.setdefault("model", v.get("model", "unknown"))
    v.setdefault("tool_schema", _sha(v.get("tool_schema", [])))
    return {k: str(v[k]) for k in ("prompt", "model", "tool_schema")}


# --------------------------------------------------------------------------- #
# trace model
# --------------------------------------------------------------------------- #
@dataclass
class Trace:
    task_id: str
    input: dict[str, Any]
    expected_tool_sequence: list[str]
    expected_output_schema: dict[str, Any]
    expected_output: dict[str, Any] | None = None
    versions: dict[str, str] = field(default_factory=dict)
    created_at: str = ""
    source: str = ""

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Trace":
        return cls(
            task_id=d["task_id"],
            input=d["input"],
            expected_tool_sequence=list(d["expected_tool_sequence"]),
            expected_output_schema=d["expected_output_schema"],
            expected_output=d.get("expected_output"),
            versions=dict(d.get("versions", {})),
            created_at=d.get("created_at", ""),
            source=d.get("source", ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "created_at": self.created_at,
            "source": self.source,
            "versions": self.versions,
            "input": self.input,
            "expected_tool_sequence": self.expected_tool_sequence,
            "expected_output_schema": self.expected_output_schema,
            "expected_output": self.expected_output,
        }

    @property
    def path(self) -> Path:
        return GOLDEN_DIR / f"{self.task_id}{TRACE_SUFFIX}"


def load_traces() -> list[Trace]:
    if not GOLDEN_DIR.is_dir():
        return []
    out = []
    for p in sorted(GOLDEN_DIR.glob(f"*{TRACE_SUFFIX}")):
        out.append(Trace.from_dict(json.loads(p.read_text())))
    return out


# --------------------------------------------------------------------------- #
# promote
# --------------------------------------------------------------------------- #
def cmd_promote(args: argparse.Namespace) -> int:
    run_task = _load_module_callable(RUNNER)
    versions = current_versions()

    if args.from_run:
        rec = json.loads(Path(args.from_run).read_text())
        result = rec["result"]
    else:
        result = run_task(task_id=args.task_id, input=args.input or {})

    if not result.get("ok", True):
        print(f"golden: refuse to promote {args.task_id}: task did not succeed", file=sys.stderr)
        return 2

    trace = Trace(
        task_id=args.task_id,
        input=result.get("input", args.input or {}),
        expected_tool_sequence=[t["name"] if isinstance(t, dict) else str(t)
                                for t in result.get("tool_calls", [])],
        expected_output_schema=result.get("output_schema", {}),
        expected_output=result.get("output") if args.include_output else None,
        versions=versions,
        created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        source=args.from_run or "live",
    )

    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    trace.path.write_text(json.dumps(trace.to_dict(), indent=2, sort_keys=True) + "\n")
    print(f"golden: promoted {args.task_id} -> {trace.path} "
          f"(tools={len(trace.expected_tool_sequence)}, "
          f"prompt={versions['prompt'][:8]}, model={versions['model']})")
    return 0


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #
def _diff(label: str, expected: Any, actual: Any) -> list[str]:
    if _stable(expected) == _stable(actual):
        return []
    e = json.dumps(expected, indent=2, sort_keys=True, default=str).splitlines()
    a = json.dumps(actual, indent=2, sort_keys=True, default=str).splitlines()
    return [f"  {label}:\n" + "\n".join(
        difflib.unified_diff(e, a, "expected", "actual", lineterm="", n=2))]


def cmd_run(args: argparse.Namespace) -> int:
    traces = load_traces()
    if args.task_id:
        traces = [t for t in traces if t.task_id == args.task_id]
    if not traces:
        print("golden: no traces found in tests/golden/", file=sys.stderr)
        return 1

    run_task = _load_module_callable(RUNNER)
    versions = current_versions()
    failures: list[str] = []

    for t in traces:
        try:
            res = run_task(task_id=t.task_id, input=t.input, versions=versions)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{t.task_id}: replay raised {type(exc).__name__}: {exc}")
            continue

        diffs = _diff("tool_sequence", t.expected_tool_sequence,
                      [c["name"] if isinstance(c, dict) else str(c)
                       for c in res.get("tool_calls", [])])
        diffs += _diff("output_schema", t.expected_output_schema,
                       res.get("output_schema", {}))
        if t.expected_output is not None and not args.no_output:
            diffs += _diff("output", t.expected_output, res.get("output"))
        if args.check_versions and t.versions and t.versions != versions:
            diffs += _diff("versions", t.versions, versions)

