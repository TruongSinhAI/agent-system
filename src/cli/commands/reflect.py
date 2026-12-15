```python
"""CLI entry point.

Adds the `reflect` command:

    python -m src.cli reflect --window 7d --write

Behaviour:
  1. Aggregate the window's tasks by category.
  2. Rank categories by volume x (1 - quality_score).
  3. Pull the top 10 highest-confidence knowledge entries.
  4. Ask an LLM to propose up to 5 concrete rule/prompt changes.
  5. Write proposals/YYYY-MM-DD.md and append to proposals/backlog.jsonl
     with status "open".

Cron (daily at 02:00):

    0 2 * * * cd /app && /usr/bin/env python -m src.cli reflect --window 7d --write >> var/log/reflect.cron.log 2>&1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

PROPOSALS_DIR = Path(os.environ.get("PROPOSALS_DIR", "proposals"))
BACKLOG_PATH = PROPOSALS_DIR / "backlog.jsonl"
MAX_PROPOSALS = 5
TOP_KNOWLEDGE = 10

WINDOW_UNITS = {"d": "days", "w": "weeks", "m": "months"}


# --------------------------------------------------------------------------
# window parsing
# --------------------------------------------------------------------------
def parse_window(spec: str) -> timedelta:
    """Parse '7d' / '2w' / '1m' into a timedelta."""
    spec = spec.strip().lower()
    if not spec or spec[-1] not in WINDOW_UNITS:
        raise ValueError(f"invalid window {spec!r}; expected e.g. '7d', '2w', '1m'")
    amount, unit = int(spec[:-1]), WINDOW_UNITS[spec[-1]]
    if amount <= 0:
        raise ValueError(f"window must be positive, got {spec!r}")
    if unit == "months":
        return timedelta(days=30 * amount)
    return timedelta(**{unit: amount})


# --------------------------------------------------------------------------
# data loading
# --------------------------------------------------------------------------
def load_tasks(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def load_knowledge(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# --------------------------------------------------------------------------
# aggregation / ranking
# --------------------------------------------------------------------------
@dataclass
class CategoryStat:
    category: str
    volume: int
    quality_score: float

    @property
    def score(self) -> float:
        return self.volume * (1.0 - self.quality_score)


def aggregate_by_category(tasks: Iterable[Dict[str, Any]]) -> List[CategoryStat]:
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for task in tasks:
        buckets.setdefault(str(task.get("category", "uncategorised")), []).append(task)

    stats: List[CategoryStat] = []
    for category, items in buckets.items():
        scores = [float(t.get("quality_score", 0.0)) for t in items if t.get("quality_score") is not None]
        quality = sum(scores) / len(scores) if scores else 0.0
        stats.append(CategoryStat(category=category, volume=len(items), quality_score=round(quality, 4)))
    return sorted(stats, key=lambda s: s.score, reverse=True)


def top_knowledge(entries: Iterable[Dict[str, Any]], k: int = TOP_KNOWLEDGE) -> List[Dict[str, Any]]:
    ranked = sorted(
        entries,
        key=lambda e: float(e.get("confidence", 0.0)),
        reverse=True,
    )
    return ranked[:k]


# --------------------------------------------------------------------------
# LLM proposal
# --------------------------------------------------------------------------
def build_prompt(stats: Sequence[CategoryStat], knowledge: Sequence[Dict[str, Any]], window: str) -> str:
    lines = [
        f"Reflect over the last {window}. Propose at most {MAX_PROPOSALS} concrete",
        "changes to rules or prompts. Each proposal must be actionable and specific.",
        "",
        "Categories ranked by volume x (1 - quality_score):",
    ]
    for s in stats:
        lines.append(f"- {s.category}: volume={s.volume} quality={s.quality_score} score={s.score:.3f}")
    lines += ["", "Highest-confidence knowledge entries:"]
    for e in knowledge:
        lines.append(f"- [{e.get('confidence', 0)}] {e.get('summary', e.get('id', 'unknown'))}")
    lines += ["", "Return JSON: {\"proposals\": [{\"title\": str, \"rationale\": str, \"diff\": str}]}"]
    return "\n".join(lines)


def call_llm(prompt: str) -> List[Dict[str, str]]:
    """Invoke the configured LLM and normalise to <= MAX_PROPOSALS items."""
    try:
        from src.llm import complete  # type: ignore
    except Exception:  # pragma: no cover - optional dependency
        return []
    raw = complete(prompt, model=os.environ.get("REFLECT_MODEL", "default"))
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return []
    proposals = payload.get("proposals", []) if isinstance(payload, dict) else []
    return proposals[:MAX_PROPOSALS]


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------
def render_markdown(day: date, window: str, stats: Sequence[CategoryStat],
                     knowledge: Sequence[Dict[str, Any]],
                     proposals: Sequence[Dict[str, str]]) -> str:
    out = [f"# Reflection {day.isoformat()}", "", f"Window: {window}", "", "## Category ranking", ""]
    out += [f"| category | volume | quality | score |", f"| --- | --- | --- | --- |"]
    out += [f"| {s.category} | {s.volume} | {s.quality_score} | {s.score:.3f} |" for s in stats]
    out += ["", "## Top knowledge entries", ""]
    out += [f"- [{e.get('confidence', 0)}] {e.get('summary', e.get('id', 'unknown'))}" for e in knowledge]
    out += ["", "## Proposed changes", ""]
    if not proposals:
        out.append("_No proposals generated._")
    for i, p in enumerate(proposals, 1):
        out += [f"### {i}. {p.get('title', 'untitled')}", "", p.get("rationale", ""), "",
                "```", p.get("diff", ""), "```", ""]
    return "\n".join(out).rstrip() + "\n"


def write_proposal(day: date, markdown: str, proposals: Sequence[Dict[str, str]]) -> Path:
    PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
    md_path = PROPOSALS_DIR / f"{day.isoformat()}.md"
    md_path.write_text(markdown, encoding="utf-8")

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with BACKLOG_PATH.open("a", encoding="utf-8") as fh:
        for p in proposals:
            fh.write(json.dumps({
                "id": f"{day.isoformat()}#{p.get('title', 'untitled')}",
                "date": day.isoformat(),
                "status": "open",
                "title": p.get("title", "untitled"),
                "rationale": p.get("rationale", ""),
                "diff