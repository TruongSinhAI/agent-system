"""Post-task quality scoring.

Runs after every successful task, judges the run against four checks with a
cheap judge model, persists the result to `scores.jsonl`, and exposes the log
via `agent score --last 100`. A score of 2 or lower is treated as a *soft
failure* and is routed through the same triage path used for hard failures.

Checks
  1. requirements   -- did the final artifact satisfy every explicit requirement
                       in the prompt?
  2. retries        -- were retries / self-corrections needed?
  3. truncation     -- was the output truncated or placeholder-laden?
  4. budget         -- was the tool budget exceeded?
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

SCORES_PATH = Path(os.environ.get("AGENT_SCORES", "scores.jsonl"))
JUDGE_MODEL = os.environ.get("AGENT_JUDGE_MODEL", "cheap-judge")
SOFT_FAILURE_THRESHOLD = 2

FLAG_REQUIREMENTS = "unmet_requirements"
FLAG_RETRIES = "retries_needed"
FLAG_TRUNCATION = "truncated_or_placeholder"
FLAG_BUDGET = "tool_budget_exceeded"

PLACEHOLDER_PATTERNS = (
    r"\bTODO\b",
    r"\bTBD\b",
    r"\bFIXME\b",
    r"\b<insert[ _].*?>",
    r"\bplaceholder\b",
    r"\.\.\.\s*\(truncated\)",
    r"\brest of (?:the )?(?:file|code|output) (?:omitted|unchanged)\b",
)
_TRUNCATION_RE = re.compile("|".join(PLACEHOLDER_PATTERNS), re.IGNORECASE)


@dataclass
class JudgeVerdict:
    """Raw judge output for a single run."""

    requirements: bool = True
    retries: bool = False
    truncation: bool = False
    budget: bool = False
    rationale: str = ""


@dataclass
class ScoreRecord:
    run_id: str
    ts: float
    score: int
    flags: list[str] = field(default_factory=list)
    verdict: dict[str, Any] = field(default_factory=dict)
    prompt: str = ""
    artifact_chars: int = 0
    retries: int = 0
    tools_used: int = 0
    tool_budget: int = 0
    soft_failure: bool = False


# --------------------------------------------------------------------------
# judge
# --------------------------------------------------------------------------

JUDGE_SYSTEM_PROMPT = """You are a strict quality judge for an autonomous coding agent.
You are given the original prompt, the final artifact, and run telemetry.
Answer four checks as JSON booleans plus a one-line rationale:
  requirements: true only if EVERY explicit requirement in the prompt is satisfied
                by the final artifact. Any dropped, partial, or silently skipped
                requirement is false.
  retries:      true if the run needed retries or self-corrections (any retry_count > 0).
  truncation:   true if the artifact is cut off, or contains placeholders such as
                TODO/TBD/.../(omitted)/<insert ...>.
  budget:       true if tools_used exceeded tool_budget.
Return only JSON: {"requirements":bool,"retries":bool,"truncation":bool,
"budget":bool,"rationale":str}"""


def _call_judge(model: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Invoke the cheap judge model. Swap the body for your provider client."""
    import json as _json

    from your_llm_client import complete  # type: ignore[import-not-found]

    raw = complete(
        model=model,
        system=JUDGE_SYSTEM_PROMPT,
        user=_json.dumps(payload, ensure_ascii=False),
        temperature=0,
        max_tokens=256,
    )
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise ValueError(f"judge returned no JSON: {raw!r}")
    return _json.loads(match.group(0))


def judge_run(
    prompt: str,
    artifact: str,
    *,
    retries: int = 0,
    tools_used: int = 0,
    tool_budget: int = 0,
    model: str = JUDGE_MODEL,
) -> JudgeVerdict:
    """Run the four checks. Telemetry-derived checks are authoritative; the
    judge model only adjudicates requirement coverage and placeholder density."""
    raw = _call_judge(
        model,
        {
            "prompt": prompt,
            "artifact": artifact,
            "telemetry": {
                "retries": retries,
                "tools_used": tools_used,
                "tool_budget": tool_budget,
            },
        },
    )
    return JudgeVerdict(
        requirements=bool(raw.get("requirements", True)),
        retries=bool(raw.get("retries", False)) or retries > 0,
        truncation=bool(raw.get("truncation", False))
        or bool(_TRUNCATION_RE.search(artifact)),
        budget=bool(raw.get("budget", False)) or (tool_budget > 0 and tools_used > tool_budget),
        rationale=str(raw.get("rationale", "")),
    )


# --------------------------------------------------------------------------
# scoring
# --------------------------------------------------------------------------


def score_from_verdict(verdict: JudgeVerdict) -> tuple[int, list[str]]:
    """Map the four checks onto a 1-5 score plus a flag list.

    5 clean, 4 one minor flag, 3 two flags or a retry, 2 a hard check miss
    (requirements/truncation/budget), 1 multiple hard misses.
    """
    flags: list[str] = []
    if not verdict.requirements:
        flags.append(FLAG_REQUIREMENTS)
    if verdict.retries:
        flags.append(FLAG_RETRIES)
    if verdict.truncation:
        flags.append(FLAG_TRUNCATION)
    if verdict.budget:
        flags.append(FLAG_BUDGET)

    hard = {FLAG_REQUIREMENTS, FLAG_TRUNCATION, FLAG_BUDGET}
    hard_misses = sum(1 for f in flags if f in hard)

    if hard_misses == 0:
        score = 5 if not flags else 4
    elif hard_misses == 1:
        score = 3 if flags == [FLAG_RETRIES] else 2
    else:
        score = 1

    return max(1, min(5, score)), flags


def score_task(
    run_id: str,
    prompt: str,
    artifact: str,
    *,
    retries: int = 0,
    tools_used: int = 0,
    tool_budget: int = 0,
    model: str = JUDGE_MODEL,
    path: Path = SCORES_PATH,
) -> ScoreRecord:
    """Judge a successful task, persist the record, and mark soft failures."""
    verdict = judge_run(
        prompt,
        artifact,
        retries=retries,
        tools_used=tools_used,
        tool_budget=tool_budget,
        model=model,
    )
    score, flags = score_from_verdict(verdict)
    record = ScoreRecord(
        run_id=run_id,
        ts=time.time(),
        score=score,
        flags=flags,
        verdict=asdict(verdict),
        prompt=prompt,
        artifact_chars=len(artifact),
        retries=retries,
        tools_used=tools_used,
        tool_budget=tool_budget,
        soft_failure=score <= SOFT_FAILURE_THRESHOLD,
    )
    append_score(record, path)
    return record


def append_score(record: ScoreRecord, path: Path = SCORES_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")


def read_scores(path: Path = SCORES_PATH, limit: int | None = None) -> list[ScoreRecord]:
    if not path.exists():
        return []
    rows: list[ScoreRecord] = []
    with path.open("r", encoding="utf-8") as