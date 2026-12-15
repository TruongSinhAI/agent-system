```python
"""Lightweight output-quality verifier for the agent ledger.

Samples a small, stratified fraction of successful tasks, scores their output
with a cheap judge model on three axes, and appends the results to
`.ledger/quality.jsonl`.  The verifier is strictly best-effort: any judge
failure is swallowed so the main pipeline is never affected.

CLI:
    quality report [--window 7d]
    quality review --min-score 3 --limit 20
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

LEDGER_DIR = Path(os.environ.get("LEDGER_DIR", ".ledger"))
QUALITY_FILE = LEDGER_DIR / "quality.jsonl"
TASKS_FILE = LEDGER_DIR / "tasks.jsonl"

SAMPLE_RATE = 0.05          # 5% of successful tasks
MIN_SAMPLE_PER_STRATUM = 1  # always keep at least one per task_type if any exist
JUDGE_MODEL = os.environ.get("QUALITY_JUDGE_MODEL", "cheap-judge")
SCORE_AXES = ("completeness", "format_conformance", "factual_grounding")
SCORE_MIN, SCORE_MAX = 1, 5

JUDGE_TIMEOUT_S = 20.0
JUDGE_MAX_RETRIES = 1

_JUDGE_PROMPT = """You are a strict but fair output grader.
Score the agent output on three axes, each an integer {min}-{max}.

axes:
  completeness         - did it do everything asked?
  format_conformance   - does it match the required shape/schema?
  factual_grounding    - are claims supported by the given context?

TASK TYPE: {task_type}
INSTRUCTION: {instruction}
CONTEXT: {context}
OUTPUT: {output}

Reply with JSON only:
{{"completeness": int, "format_conformance": int, "factual_grounding": int,
  "note": str}}"""


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_window(window: str) -> timedelta:
    """Parse '7d', '24h', '30m', '1w' into a timedelta."""
    window = (window or "7d").strip().lower()
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    if window[-1] in units:
        try:
            return timedelta(seconds=int(window[:-1]) * units[window[-1]])
        except ValueError:
            pass
    raise SystemExit(f"unrecognised --window value: {window!r}")


def _clamp_score(value: Any) -> int:
    try:
        score = int(round(float(value)))
    except (TypeError, ValueError):
        return SCORE_MIN
    return max(SCORE_MIN, min(SCORE_MAX, score))


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _append_jsonl(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# Judge model
# --------------------------------------------------------------------------

JudgeFn = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]


def _default_judge(prompt: str, _meta: Mapping[str, Any]) -> Mapping[str, Any]:
    """Cheap-model call.  Overridable for tests via VerifierAgent(judge=...)."""
    import urllib.error
    import urllib.request

    endpoint = os.environ.get("JUDGE_ENDPOINT", "http://localhost:8111/v1/completions")
    payload = json.dumps(
        {"model": JUDGE_MODEL, "prompt": prompt, "temperature": 0, "max_tokens": 200}
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=payload, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=JUDGE_TIMEOUT_S) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    text = body.get("text") or body.get("completion") or ""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("judge returned non-JSON")
    return json.loads(text[start : end + 1])


# --------------------------------------------------------------------------
# Verifier agent
# --------------------------------------------------------------------------


@dataclass
class VerifierAgent:
    """Samples successful tasks and scores them with a cheap judge model."""

    sample_rate: float = SAMPLE_RATE
    judge: JudgeFn = _default_judge
    rng: random.Random = field(default_factory=random.Random)
    quality_path: Path = QUALITY_FILE
    tasks_path: Path = TASKS_FILE
    seed: Optional[int] = None

    def __post_init__(self) -> None:
        if self.seed is not None:
            self.rng = random.Random(self.seed)

    # -- sampling ---------------------------------------------------------

    def stratified_sample(
        self, tasks: Sequence[Mapping[str, Any]]
    ) -> List[Mapping[str, Any]]:
        """Sample `sample_rate` of tasks, stratified by `task_type`."""
        strata: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
        for task in tasks:
            if task.get("status") != "success":
                continue
            strata[str(task.get("task_type") or "unknown")].append(task)

        picked: List[Mapping[str, Any]] = []
        for task_type, members in strata.items():
            n = int(len(members) * self.sample_rate)
            n = max(n, MIN_SAMPLE_PER_STRATUM) if members else 0
            n = min(n, len(members))
            if n:
                picked.extend(self.rng.sample(members, n))
        self.rng.shuffle(picked)
        return picked

    # -- scoring ----------------------------------------------------------

    def score(self, task: Mapping[str, Any]) -> Optional[Dict[str, int]]:
        prompt = _JUDGE_PROMPT.format(
            task_type=task.get("task_type", "unknown"),
            instruction=task.get("instruction", ""),
            context=task.get("context", ""),
            output=task.get("output", ""),
        )
        for attempt in range(JUDGE_MAX_RETRIES + 1):
            try:
                verdict = self.judge(prompt, {"model": JUDGE_MODEL})
                return {axis: _clamp_score(verdict.get(axis)) for axis in SCORE_AXES}
            except Exception:
                # Judge model error -> retry once, then give up silently.
                if attempt >= JUDGE_MAX_RETRIES:
                    return None
                time.sleep(0.5)
        return None

    # -- entry point ------------------------------------------------------

    def run(self, tasks: Optional[Sequence[Mapping[str, Any]]] = None) -> int:
        """Score a stratified sample.  Never raises; returns number written."""
        try:
            if tasks is None:
                tasks = _read_jsonl(self.tasks_path)
            written = 0
            for task in self.stratified_sample(tasks):
                scores = self.score(task)
                if scores is None:
                    continue  # silent failure, main pipeline unaffected
                row = {
                    "ts": _iso(_now()),
                    "task_id": task.get("id