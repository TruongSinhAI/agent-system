"""Regression suite for prompt / model / tool changes.

Builder
    Samples N=25 historical tasks, stratified by task type, into
    ``fixtures/regression_suite.jsonl``.  Each line carries the replay input,
    the expected output schema, and a latency budget.

Runner
    ``pytest tests/test_regression.py`` replays every fixture against the
    current prompt, model, and tool versions and diffs the results against the
    recorded expectations.

Hook
    Run on every prompt or model change::

        # .pre-commit-config.yaml
        repos:
          - repo: local
            hooks:
              - id: regression-suite
                name: regression-suite
                entry: python tests/test_regression.py --replay
                language: system
                pass_filenames: false
                files: ^(prompts/|config/model.*|tools/|tests/test_regression\\.py)$

    ``python tests/test_regression.py --install-hook`` writes that block for
    you; ``--build`` regenerates the fixture file.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = REPO_ROOT / "fixtures" / "regression_suite.jsonl"
HISTORY_PATH = REPO_ROOT / "fixtures" / "historical_tasks.jsonl"
PRECOMMIT_PATH = REPO_ROOT / ".pre-commit-config.yaml"

SAMPLE_SIZE = 25
SEED = 20240514
REPLAY_ATTEMPTS = 3

# Stratification weights: share of the 25 samples per task type.
STRATA: Dict[str, int] = {
    "extraction": 7,
    "summarization": 5,
    "code_generation": 5,
    "classification": 4,
    "retrieval_qa": 4,
}

# Per-task-type latency budgets, in seconds, measured end to end.
LATENCY_BUDGETS: Dict[str, float] = {
    "extraction": 4.0,
    "summarization": 8.0,
    "code_generation": 12.0,
    "classification": 3.0,
    "retrieval_qa": 6.0,
}

# Expected output schema per task type.  ``required`` lists object keys that
# must be present; ``types`` maps each key to an accepted JSON type name.
OUTPUT_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "extraction": {
        "required": ["records", "confidence"],
        "types": {"records": "array", "confidence": "number"},
        "item_schema": {"required": ["field", "value"], "types": {"field": "string", "value": "any"}},
    },
    "summarization": {
        "required": ["summary", "bullets"],
        "types": {"summary": "string", "bullets": "array"},
        "item_schema": {"required": [], "types": {}},
    },
    "code_generation": {
        "required": ["language", "code", "tests"],
        "types": {"language": "string", "code": "string", "tests": "array"},
        "item_schema": {"required": [], "types": {}},
    },
    "classification": {
        "required": ["label", "scores"],
        "types": {"label": "string", "scores": "object"},
        "item_schema": {"required": [], "types": {}},
    },
    "retrieval_qa": {
        "required": ["answer", "citations"],
        "types": {"answer": "string", "citations": "array"},
        "item_schema": {"required": ["doc_id"], "types": {"doc_id": "string"}},
    },
}

JSON_TYPE_NAMES = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
    "any": object,
}


# --------------------------------------------------------------------------
# Version fingerprint
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class VersionStamp:
    """Identifies the prompt / model / tool triple under test."""

    prompt: str
    model: str
    tools: str

    def as_dict(self) -> Dict[str, str]:
        return {"prompt": self.prompt, "model": self.model, "tools": self.tools}

    def label(self) -> str:
        return f"prompt={self.prompt} model={self.model} tools={self.tools}"


def _hash_dir(path: Path) -> str:
    import hashlib

    if not path.exists():
        return "absent"
    digest = hashlib.sha256()
    for child in sorted(p for p in path.rglob("*") if p.is_file()):
        digest.update(child.relative_to(path).as_posix().encode())
        digest.update(child.read_bytes())
    return digest.hexdigest()[:12]


def current_versions() -> VersionStamp:
    """Fingerprint the prompt, model, and tool definitions in the repo."""
    prompt = _hash_dir(REPO_ROOT / "prompts")
    model = _hash_dir(REPO_ROOT / "config")
    tools = _hash_dir(REPO_ROOT / "tools")
    return VersionStamp(prompt=prompt, model=model, tools=tools)


# --------------------------------------------------------------------------
# Builder
# --------------------------------------------------------------------------
@dataclass
class Fixture:
    id: str
    task_type: str
    input: Dict[str, Any]
    expected_schema: Dict[str, Any]
    latency_budget_s: float
    source: str
    recorded_at: str

    def to_json(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "task_type": self.task_type,
                "input": self.input,
                "expected_schema": self.expected_schema,
                "latency_budget_s": self.latency_budget_s,
                "source": self.source,
                "recorded_at": self.recorded_at,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, line: str) -> "Fixture":
        payload = json.loads(line)
        return cls(
            id=payload["id"],
            task_type=payload["task_type"],
            input=payload["input"],
            expected_schema=payload["expected_schema"],
            latency_budget_s=payload["latency_budget_s"],
            source=payload.get("source", "unknown"),
            recorded_at=payload.get("recorded_at", ""),
        )


def _read_history() -> List[Dict[str, Any]]:
    if not HISTORY_PATH.exists():
        return []
    with HISTORY_PATH.open() as handle:
        return [json.loads(line) for line in handle if line.strip()]


def stratified_sample(
    history: Sequence[Mapping[str, Any]],
    n: int = SAMPLE_SIZE,
    seed: int = SEED,
) -> List[Dict[str, Any]]