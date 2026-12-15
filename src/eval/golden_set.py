#!/usr/bin/env python3
"""eval - regression harness for the build.

Subcommands
-----------
  eval run  [--set golden] [--parallel N] [--gate]
      Executes a curated golden set against the current build, asserts the
      expected artifacts declared in config/eval/expected/*.yaml and writes
      metrics/eval/{run_id}.json.  With --gate the process exits non-zero when
      the pass rate drops more than 4 percentage points below the previous
      run's pass rate.

  eval add  --from-trace <task_id> [--set golden] [--note TEXT]
      Promotes a real production trace into the golden set.

  eval seed [--limit 25]
      Re-seeds the golden set from the 25 highest-recurrence task_signatures
      reported by trace_distiller.

CI invokes `eval run --set golden --parallel 4 --gate` on every push to main;
the pre-deploy hook invokes the same command before the artifact is promoted.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
GOLDEN_DIR = REPO_ROOT / "config" / "eval" / "golden"
EXPECTED_DIR = REPO_ROOT / "config" / "eval" / "expected"
METRICS_DIR = REPO_ROOT / "metrics" / "eval"
TRACES_DIR = REPO_ROOT / "metrics" / "traces"

DEFAULT_SET = "golden"
DEFAULT_PARALLEL = 4
SEED_LIMIT = 25
GATE_DELTA_PP = 4.0


# --------------------------------------------------------------------------- #
# tiny yaml helpers (subset: block maps, block lists, scalars)
# --------------------------------------------------------------------------- #
def _coerce(value: str) -> Any:
    v = value.strip()
    if not v:
        return ""
    if v.startswith(("'", '"')) and v.endswith(v[0]) and len(v) >= 2:
        return v[1:-1]
    low = v.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "none", "~"):
        return None
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        pass
    return v


def parse_simple_yaml(text: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Any]] = [(-1, root)]
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if line.startswith("- "):
            item = line[2:].strip()
            if not isinstance(parent, list):
                raise ValueError("list item outside of a list")
            if ":" in item:
                key, _, val = item.partition(":")
                node: Dict[str, Any] = {key.strip(): _coerce(val)}
                parent.append(node)
                stack.append((indent, node))
            else:
                parent.append(_coerce(item))
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        if val == "":
            node: Dict[str, Any] = {}
            if isinstance(parent, dict):
                parent[key] = node
            stack.append((indent, node))
        else:
            if isinstance(parent, dict):
                parent[key] = _coerce(val)
    return root


def dump_simple_yaml(data: Dict[str, Any]) -> str:
    def emit(node: Any, indent: int) -> List[str]:
        pad = " " * indent
        out: List[str] = []
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, (dict, list)) and v:
                    out.append(f"{pad}{k}:")
                    out.extend(emit(v, indent + 2))
                elif isinstance(v, list):
                    out.append(f"{pad}{k}: []")
                elif isinstance(v, dict):
                    out.append(f"{pad}{k}: {{}}")
                else:
                    out.append(f"{pad}{k}: {v}")
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, dict):
                    first = True
                    for k, v in item.items():
                        prefix = "- " if first else "  "
                        out.append(f"{pad}{prefix}{k}: {v}")
                        first = False
                else:
                    out.append(f"{pad}- {item}")
        return out

    return "\n".join(emit(data, 0)) + "\n"


def read_yaml(path: Path) -> Dict[str, Any]:
    return parse_simple_yaml(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# golden set
# --------------------------------------------------------------------------- #
@dataclass
class Task:
    task_id: str
    task_signature: str
    prompt: str
    source: str = "seeded"
    trace_id: Optional[str] = None
    note: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "task_id": self.task_id,
            "task_signature": self.task_signature,
            "prompt": self.prompt,
            "source": self.source,
        }
        if self.trace_id:
            d["trace_id"] = self.trace_id
        if self.note:
            d["note"] = self.note
        d.update(self.extra)
        return d


def load_tasks(set_name: str) -> List[Task]:
    path = GOLDEN_DIR / f"{set_name}.yaml"
    if not path.exists():
        return []
    data = read_yaml(path)
    tasks: List[Task] = []
    for entry in data.get("tasks", []) or []:
        if not isinstance(entry, dict):
            continue
        tasks.append(
            Task(
                task_id=str(entry.get("task_id", "")),
                task_signature=str(entry.get("task_signature", "")),
                prompt=str(entry.get("prompt", "")),
                source=str(entry.get("source", "seeded")),
                trace_id=entry.get("trace_id"),
                note=str(entry.get("note", "")),
            )
        )
    return tasks


def save_tasks(set_name: str, tasks: Iterable[Task]) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    payload = {"set": set_name, "tasks": [t.to_dict() for t in tasks]}
    (GOLDEN_DIR / f"{set_name}.yaml").write_text(dump_simple_yaml(payload), encoding="utf-8")


# --------------------------------------------------------------------------- #
# trace_distiller integration
# --------------------------------------------------------------------------- #
def top_signatures(limit: int = SEED_LIMIT) -> List[Dict[str, Any]]:
    """Ask trace_distiller for the highest-recurrence task_signatures."""
    cmd = [
        sys.executable,
        str(REPO_ROOT / "tools" / "trace_distiller.py"),
        "--top-signatures",
        str(limit),
        "--json",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True,