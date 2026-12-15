"""canary.py — deterministic golden-task regression harness for the model/prompt stack.

Adds a `canary run` CLI command that executes a small (10-15) set of deterministic,
low-cost golden tasks -- one per task type -- against pinned fixtures, asserts the
expected outputs and quality_score thresholds, appends the run to
`data/canary_history.jsonl`, and renders a trend line for the dashboard.

Every run is tagged with the current model version and prompt version so that any
regression is attributable to a specific change. On regression the command exits
non-zero (fails loudly) and posts to the configured alert channel.

Daily suite: `DAILY_SUITE` holds 10 fixed synthetic tasks -- one per supported
capability -- each with a deterministic expected-output assertion. It is executed
at 00:00 (cron) and on every deploy hook; results land in
`logs/canary/YYYY-MM-DD.json` and any non-pass raises an alert.

Usage:
    canary run                       # full golden suite
    canary run --task-type summarize # single task type
    canary run --dry-run             # resolve + plan only, no model calls
    canary run --json                # machine-readable summary on stdout
    canary daily                     # run the daily suite + write daily log
    canary report --last 30d         # pass-rate trend line, last 30 days
    canary trend                     # render trend line only (no execution)

Cron / deploy wiring:
    0 0 * * *  cd /srv/app && canary daily >> logs/canary/cron.log 2>&1
    # deploy hook: canary daily || canary alert --reason deploy-regression
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import json
import os
import pathlib
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths / configuration
# --------------------------------------------------------------------------- #

REPO_ROOT = pathlib.Path(__file__).resolve().parent
DATA_DIR = REPO_ROOT / "data"
FIXTURE_DIR = REPO_ROOT / "fixtures" / "canary"
LOG_DIR = REPO_ROOT / "logs" / "canary"
HISTORY_PATH = DATA_DIR / "canary_history.jsonl"
VERSIONS_PATH = REPO_ROOT / "VERSIONS.json"

HISTORY_MAX_BYTES = 8 * 1024 * 1024  # rotate once past this
TREND_WINDOW = int(os.environ.get("CANARY_TREND_WINDOW", "20"))
SPARKLINE = " .:-=+*#%@"

ALERT_WEBHOOK = _env_default = os.environ.get("CANARY_ALERT_WEBHOOK", "")
ALERT_ON_FAILURE = os.environ.get("CANARY_ALERT_ON_FAILURE", "1") != "0"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default) or default


# --------------------------------------------------------------------------- #
# Version tagging -- every run is attributable
# --------------------------------------------------------------------------- #


@dataclasses.dataclass(frozen=True)
class VersionTag:
    """Immutable identity of the model + prompt build under test."""

    model: str
    prompt_version: str
    harness_version: str
    fixture_digest: str

    def as_dict(self) -> Dict[str, str]:
        return dataclasses.asdict(self)

    def label(self) -> str:
        return f"{self.model}@{self.prompt_version}"


HARNESS_VERSION = "1.1.0"


def fixture_digest() -> str:
    """Stable digest over all pinned fixtures.

    If a fixture changes, the digest changes, and any quality delta is flagged as
    'fixtures moved' rather than silently compared against stale baselines.
    """
    h = hashlib.sha256()
    if not FIXTURE_DIR.exists():
        return "no-fixtures"
    for path in sorted(FIXTURE_DIR.rglob("*")):
        if path.is_file():
            h.update(str(path.relative_to(FIXTURE_DIR)).encode())
            h.update(path.read_bytes())
    return h.hexdigest()[:16]


def resolve_version_tag() -> VersionTag:
    """Read model/prompt versions from VERSIONS.json, falling back to env vars."""
    data: Dict[str, Any] = {}
    if VERSIONS_PATH.exists():
        try:
            data = json.loads(VERSIONS_PATH.read_text())
        except json.JSONDecodeError as exc:  # pragma: no cover - defensive
            raise SystemExit(f"cannot parse {VERSIONS_PATH}: {exc}")
    return VersionTag(
        model=_env("CANARY_MODEL", data.get("model", "unknown-model")),
        prompt_version=_env("CANARY_PROMPT_VERSION", data.get("prompt_version", "unknown")),
        harness_version=HARNESS_VERSION,
        fixture_digest=fixture_digest(),
    )


# --------------------------------------------------------------------------- #
# Golden tasks
# --------------------------------------------------------------------------- #


@dataclasses.dataclass(frozen=True)
class GoldenTask:
    """One deterministic, low-cost golden task."""

    task_type: str
    fixture: str
    expected: str
    min_quality: float          # hard floor -- below this is a regression
    max_tokens: int             # cost guard
    temperature: float = 0.0    # determinism
    seed: int = 1337
    timeout_s: float = 20.0
    tags: Tuple[str, ...] = ()

    def fixture_path(self) -> pathlib.Path:
        return FIXTURE_DIR / self.fixture


@dataclasses.dataclass(frozen=True)
class TaskResult:
    task_type: str
    ok: bool
    quality_score: float
    expected: str
    actual: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    error: Optional[str] = None
    notes: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        d = dataclasses.asdict(self)
        d["tags"] = list(self.tags) if isinstance(self.tags, list) else list(self.tags)
        return d


# --- deterministic scorers -------------------------------------------------- #
# Scoring is intentionally cheap and local: exact match, normalized token overlap,
# and a schema check. No judge model is invoked, so the canary stays low-cost.


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


def score_exact(expected: str, actual: str) -> float:
    if not expected.strip():
        return 1.0
    return 1.0 if _norm(expected) == _norm(actual) else 0.0


def score_contains(expected: str, actual: str) -> float:
    parts = [p for p in (_norm(x) for x in expected.split("|")) if p]
    if not parts:
        return 1.0
    hay = _norm(actual)
    return sum(1 for p in parts if p in hay) / len(parts)


def score_token_f1(expected: str, actual: str) -> float