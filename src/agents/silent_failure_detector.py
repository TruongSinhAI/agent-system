"""Verifier agent: samples successful tasks and re-checks output against acceptance criteria.

Adds:
  * agent type: ``verifier``
  * config keys: ``verifier.sample_rate``, ``verifier.rubric_prompt``, ``verifier.alert_below``
  * telemetry rows in ``data/telemetry/tasks.ndjson`` with ``verified`` / ``confidence``
  * CLI: ``verify audit --since 7d``
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Protocol

TELEMETRY_PATH = Path("data/telemetry/tasks.ndjson")

DEFAULT_CONFIG: Dict[str, Any] = {
    "verifier": {
        # Fraction of successful tasks re-checked, e.g. 0.05 == 5%.
        "sample_rate": 0.05,
        # Prompt sent to the verifier agent with the rubric.
        "rubric_prompt": (
            "You are a strict verifier. You are given a task's stated acceptance "
            "criteria and the agent's actual output. Score the output against each "
            "criterion independently. Return JSON: "
            '{"verdict": "true|false", "confidence": 0.0-1.0, '
            '"failed_criteria": [str], "rationale": str}.'
        ),
        # Successes with confidence below this threshold raise an alert.
        "alert_below": 0.70,
    }
}


def get_config(root: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if root:
        for section, values in root.items():
            if isinstance(values, dict) and isinstance(cfg.get(section), dict):
                cfg[section].update(values)
            else:
                cfg[section] = values
    return cfg


# --------------------------------------------------------------------------
# Agent plumbing
# --------------------------------------------------------------------------


class ModelClient(Protocol):
    def complete(self, prompt: str, context: Dict[str, Any]) -> str:  # pragma: no cover
        ...


@dataclass
class TaskRecord:
    task_id: str
    status: str
    acceptance_criteria: List[str] = field(default_factory=list)
    output: str = ""
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class Verification:
    task_id: str
    verified: str  # "true" | "false" | "skipped"
    confidence: float
    failed_criteria: List[str] = field(default_factory=list)
    rationale: str = ""
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_row(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verified": self.verified,
            "confidence": round(self.confidence, 4),
            "failed_criteria": self.failed_criteria,
            "rationale": self.rationale,
            "ts": self.ts.isoformat(),
        }


class VerifierAgent:
    """Samples N% of successful tasks and re-checks them against the rubric."""

    name = "verifier"

    def __init__(
        self,
        client: ModelClient,
        config: Optional[Dict[str, Any]] = None,
        telemetry_path: Path = TELEMETRY_PATH,
        rng=None,
    ) -> None:
        self.client = client
        self.config = get_config(config)["verifier"]
        self.telemetry_path = telemetry_path
        self._rng = rng

    # -- sampling ---------------------------------------------------------

    def _random(self) -> float:
        if self._rng is not None:
            return self._rng.random()
        import random

        return random.random()

    def should_sample(self, task: TaskRecord) -> bool:
        if task.status != "success":
            return False
        return self._random() < float(self.config["sample_rate"])

    # -- verification -----------------------------------------------------

    def verify(self, task: TaskRecord) -> Verification:
        if not self.should_sample(task):
            return Verification(task_id=task.task_id, verified="skipped", confidence=0.0)

        prompt = (
            f"{self.config['rubric_prompt']}\n\n"
            f"ACCEPTANCE CRITERIA:\n"
            + "\n".join(f"- {c}" for c in task.acceptance_criteria)
            + f"\n\nOUTPUT:\n{task.output}\n"
        )
        raw = self.client.complete(prompt, {"task_id": task.task_id})
        parsed = _parse_verdict(raw)
        return Verification(
            task_id=task.task_id,
            verified=parsed["verdict"],
            confidence=parsed["confidence"],
            failed_criteria=parsed["failed_criteria"],
            rationale=parsed["rationale"],
        )

    # -- telemetry ---------------------------------------------------------

    def run(self, tasks: Iterable[TaskRecord]) -> List[Verification]:
        results: List[Verification] = []
        for task in tasks:
            v = self.verify(task)
            results.append(v)
            self._append(v)
            if v.verified == "true" and v.confidence < float(self.config["alert_below"]):
                _alert(f"low-confidence success {task.task_id}: {v.confidence:.2f}")
        return results

    def _append(self, verification: Verification) -> None:
        self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
        with self.telemetry_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(verification.to_row(), sort_keys=True) + "\n")


def _parse_verdict(raw: str) -> Dict[str, Any]:
    match = re.search(r"\{.*\}", raw, re.S)
    if match:
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            data = {}
    else:
        data = {}
    verdict = str(data.get("verdict", "false")).lower()
    if verdict not in ("true", "false"):
        verdict = "false"
    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    failed = data.get("failed_criteria") or []
    return {
        "verdict": verdict,
        "confidence": confidence,
        "failed_criteria": [str(f) for f in failed],
        "rationale": str(data.get("rationale", "")),
    }


def _alert(message: str) -> None:
    sink = os.environ.get("VERIFIER_ALERT_SINK")
    if sink:
        with open(sink, "a", encoding="utf-8") as fh:
            fh.write(message + "\n")
    else:
        print(f"[verifier] ALERT {message}")


# --------------------------------------------------------------------------
# CLI: verify audit --since 7d
# --------------------------------------------------------------------------

_DURATION_RE = re.compile(r"^(\d+)([smhdw])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_since(value: str) -> datetime:
    match = _DURATION_RE.match(value.strip().lower())
    if not match:
        raise ValueError(f"invalid --since value: {value!r} (use e.g. 7d, 12h, 30m)")
    amount, unit = int(match.group(1)), match.group(2)
    return datetime.now(timezone.utc) - timedelta(seconds=amount * _UNIT_SECONDS[unit])


def read_telemetry(path: Path = TELEMETRY_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line