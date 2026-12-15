```python
"""Post-task hook: self-critique, reflection log, rule promotion, quality metric.

Fires after every task, on status=success AND status=failure. Runs a cheap
self-critique LLM call, persists the reflection to kb/reflections.jsonl,
auto-promotes recurring friction points into rules/candidates/, and emits
task.quality_score for the metrics backend.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(os.environ.get("AGENT_REPO_ROOT", "."))
REFLECTIONS_PATH = REPO_ROOT / "kb" / "reflections.jsonl"
CANDIDATES_DIR = REPO_ROOT / "rules" / "candidates"

PROMOTION_THRESHOLD = 3
PROMOTION_WINDOW_DAYS = 7
SCORE_MIN, SCORE_MAX = 1, 5

CRITIQUE_SYSTEM_PROMPT = (
    "You are a terse self-critic for an autonomous coding agent. "
    "Judge the task that just finished. Reply with JSON only, no prose."
)

CRITIQUE_USER_TEMPLATE = """\
TASK
{task}

STATUS: {status}
ARTIFACTS/DIFF SUMMARY
{artifacts}

Return JSON exactly of the form:
{{
  "quality_score": <int 1-5>,
  "friction_points": [<short string>, ...],
  "reusable_pattern": <string or null>,
  "suggested_rule": <string or null>
}}

Rules:
- quality_score: 1 = broken/abandoned, 3 = correct but costly, 5 = clean, minimal, reusable.
- friction_points: at most 5, each <= 120 chars, phrased as a recurring obstacle
  (e.g. "missing type stubs for vendored deps"), not a one-off error message.
- reusable_pattern: null unless a transferable technique was used.
- suggested_rule: null unless a durable, checkable rule is warranted.
"""


@dataclass
class Critique:
    quality_score: int
    friction_points: list[str] = field(default_factory=list)
    reusable_pattern: str | None = None
    suggested_rule: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "quality_score": self.quality_score,
            "friction_points": self.friction_points,
            "reusable_pattern": self.reusable_pattern,
            "suggested_rule": self.suggested_rule,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def clamp_score(value: Any) -> int:
    try:
        score = int(value)
    except (TypeError, ValueError):
        return 3
    return max(SCORE_MIN, min(SCORE_MAX, score))


def run_critique_llm(task: str, status: str, artifacts: str, client: Any) -> Critique:
    """Cheap self-critique call. `client` must expose client.complete(system, user) -> str."""
    raw = client.complete(
        CRITIQUE_SYSTEM_PROMPT,
        CRITIQUE_USER_TEMPLATE.format(task=task, status=status, artifacts=artifacts or "(none)"),
        model=os.environ.get("CRITIQUE_MODEL", "cheap"),
        max_tokens=400,
        temperature=0,
    )
    payload = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    points = payload.get("friction_points") or []
    if not isinstance(points, list):
        points = [str(points)]
    return Critique(
        quality_score=clamp_score(payload.get("quality_score")),
        friction_points=[str(p).strip()[:120] for p in points if str(p).strip()][:5],
        reusable_pattern=payload.get("reusable_pattern") or None,
        suggested_rule=payload.get("suggested_rule") or None,
    )


def append_reflection(record: dict[str, Any]) -> None:
    REFLECTIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with REFLECTIONS_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def read_reflections() -> list[dict[str, Any]]:
    if not REFLECTIONS_PATH.exists():
        return []
    out = []
    with REFLECTIONS_PATH.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _key(friction_point: str) -> str:
    return " ".join(friction_point.lower().split())


def promote_recurring_frictions(
    window_days: int = PROMOTION_WINDOW_DAYS,
    threshold: int = PROMOTION_THRESHOLD,
) -> list[Path]:
    """Any friction_point seen >= threshold times in the last window_days days
    becomes a candidate rule for human approval."""
    cutoff = _now() - timedelta(days=window_days)
    counts: Counter[str] = Counter()
    samples: dict[str, str] = {}
    for rec in read_reflections():
        ts = rec.get("ts")
        if not ts:
            continue
        try:
            seen_at = datetime.fromisoformat(ts)
        except ValueError:
            continue
        if seen_at < cutoff:
            continue
        for fp in rec.get("friction_points") or []:
            k = _key(fp)
            counts[k] += 1
            samples.setdefault(k, fp)

    written: list[Path] = []
    CANDIDATES_DIR.mkdir(parents=True, exist_ok=True)
    for key, count in counts.items():
        if count < threshold:
            continue
        slug = key.replace(" ", "-")[:60]
        path = CANDIDATES_DIR / f"{slug}.md"
        if path.exists():
            continue
        path.write_text(
            "\n".join(
                [
                    f"# Candidate rule: {samples[key]}",
                    "",
                    f"- seen: {count}x in the last {window_days} days",
                    f"- promoted: {_now().isoformat()}",
                    "- status: pending human approval",
                    "",
                    "## Proposed rule",
                    f"When this friction recurs, encode it as a durable rule: {samples[key]}.",
                    "",
                    "## Evidence",
                    "kb/reflections.jsonl (filter friction_points)",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        written.append(path)
    return written


def emit_metric(scores: Iterable[int], name: str = "task.quality_score") -> None:
    """Expose the score distribution as metric task.quality_score."""
    vals = [s for s in scores if SCORE_MIN <= s <= SCORE_MAX]
    if not vals:
        return
    dist = {f"score_{i}": 0 for i in range(SCORE_MIN, SCORE_MAX + 1)}
    for v in vals:
        dist[f"score_{v}"] += 1
    payload = {
        "name": name,
        "type": "distribution",
        "count": len(vals),
        "mean": round(statistics.fmean(vals), 3),
        "median": statistics.median(vals),
        "min": min(vals),
        "max": max(vals),
        "buckets": dist,
        "ts": _now().isoformat(),
    }
    metrics_path = REPO_ROOT / "kb" / "metrics.jsonl"
    with metrics_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, sort_keys=True) + "\n")


def post_task_hook(
    *,
    task: str,
    status: str,
    artifacts: str = "",
    task_id: str = "",
    client: Any,
    emit: Any = emit_metric,
) -> dict[str, Any]:
    """Entry point. Fires for every terminal status, success