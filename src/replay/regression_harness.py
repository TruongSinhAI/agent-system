"""replay.py — golden-task replay harness for the prompt/rule pipeline.

Subcommands
-----------
  replay snapshot [--count 25] [--seed 0] [--out tests/golden]
      Freeze N *representative* successful tasks (their inputs plus an
      expected-output fingerprint) into tests/golden/*.json, plus a
      MANIFEST.json describing the frozen set.

  replay run [--golden tests/golden] [--max-drift 5.0] [--engine MOD:fn]
      Re-execute every golden task against the *current* prompt set, config
      and rule set, diff the produced output fingerprints against the
      recorded expectations, report the drift percentage and exit 1 when
      drift exceeds the threshold.

  replay ci [--write]
      Emit (or write) the CI wiring so that any prompt / rule / config edit
      must pass `replay run` before the change can land.

Exit codes: 0 = no drift (or drift <= threshold), 1 = drift > threshold,
2 = harness/usage error.

Only the standard library is required.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import random
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_GOLDEN_DIR = REPO_ROOT / "tests" / "golden"
DEFAULT_TASKS_DIR = REPO_ROOT / "tasks"
DEFAULT_RUNS_DIR = REPO_ROOT / "runs"
DEFAULT_PROMPTS_DIR = REPO_ROOT / "prompts"
DEFAULT_RULES_DIR = REPO_ROOT / "rules"
DEFAULT_CONFIG = REPO_ROOT / "config.json"

HARNESS_VERSION = 1
MAX_DRIFT_PCT = 5.0
SUCCESS_STATUSES = {"success", "ok", "passed", "done", "completed"}


# --------------------------------------------------------------------------- #
# normalisation / fingerprinting
# --------------------------------------------------------------------------- #

_WS = re.compile(r"[ \t]+")
_NL = re.compile(r"\r\n?")


def normalize_text(text: str) -> str:
    """Canonicalise an output string so fingerprints are stable across runs."""
    text = _NL.sub("\n", text)
    text = "\n".join(_WS.sub(" ", line).strip() for line in text.split("\n"))
    return text.strip()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fingerprint_output(output: Any, ignore_fields: Sequence[str] = ()) -> str:
    """Fingerprint a task output.

    Strings are normalised then hashed; structured outputs are hashed after
    canonical JSON serialisation with `ignore_fields` pruned recursively.
    """
    if isinstance(output, str):
        return sha256_hex(normalize_text(output).encode("utf-8"))
    payload = _prune(output, set(ignore_fields))
    return sha256_hex(canonical_json(payload).encode("utf-8"))


def _prune(value: Any, drop: set) -> Any:
    if isinstance(value, dict):
        return {k: _prune(v, drop) for k, v in value.items() if k not in drop}
    if isinstance(value, list):
        return [_prune(v, drop) for v in value]
    return value


# --------------------------------------------------------------------------- #
# environment (prompt + config + rules) fingerprint
# --------------------------------------------------------------------------- #


def _hash_tree(root: Path) -> Dict[str, str]:
    if not root.exists():
        return {}
    out: Dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            out[rel] = sha256_hex(path.read_bytes())
    return out


def environment_fingerprint(
    prompts: Path, rules: Path, config: Path
) -> Dict[str, Any]:
    prompts_map = _hash_tree(prompts)
    rules_map = _hash_tree(rules)
    config_hash = (
        sha256_hex(config.read_bytes()) if config.exists() else sha256_hex(b"")
    )
    env = {
        "prompts": prompts_map,
        "rules": rules_map,
        "config": config_hash,
    }
    env["digest"] = sha256_hex(
        canonical_json(
            {"p": prompts_map, "r": rules_map, "c": config_hash}
        ).encode("utf-8")
    )
    return env


# --------------------------------------------------------------------------- #
# task store
# --------------------------------------------------------------------------- #


@dataclass
class Task:
    task_id: str
    inputs: Dict[str, Any]
    output: Any
    status: str = "success"
    tags: List[str] = field(default_factory=list)
    source: str = ""

    @property
    def key(self) -> str:
        return self.task_id

    def is_success(self) -> bool:
        return self.status.strip().lower() in SUCCESS_STATUSES


def _coerce_task(raw: Mapping[str, Any], source: str) -> Task | None:
    task_id = raw.get("id") or raw.get("task_id")