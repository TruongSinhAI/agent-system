```python
"""Retrieval-augmented knowledge injection for the agent system prompt.

Loads knowledge entries from ``data/knowledge/base.json``, scores them by
lexical overlap with the query plus an exponential recency decay, and renders
the top ``k`` matches as a delimited ``<knowledge>`` block that is inserted
into the system prompt *above* the task payload.

Environment flags:
    KB_INJECT_MAX_TOKENS  maximum estimated tokens for the rendered block
                          (default 400).  The block is truncated by dropping
                          the lowest-scoring entries until it fits.
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Tuple

KNOWLEDGE_PATH = Path(__file__).resolve().parent / "data" / "knowledge" / "base.json"
DEFAULT_MAX_TOKENS = 400
RECENCY_TAU_DAYS = 30.0

BLOCK_OPEN = "<knowledge>"
BLOCK_CLOSE = "</knowledge>"


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #
def kb_inject_max_tokens() -> int:
    """Return the configured token budget for the knowledge block."""
    raw = os.environ.get("KB_INJECT_MAX_TOKENS")
    if raw is None:
        return DEFAULT_MAX_TOKENS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_TOKENS
    return value if value > 0 else 0


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def _load_entries(path: Path = KNOWLEDGE_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        data = data.get("entries", [])
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict) and e.get("claim")]


# --------------------------------------------------------------------------- #
# scoring
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> set:
    return {t for t in "".join(c if c.isalnum() else " " for c in text.lower()).split() if t}


def _overlap(query_tokens: set, entry: Dict[str, Any]) -> float:
    if not query_tokens:
        return 0.0
    entry_tokens = _tokenize(str(entry.get("claim", ""))) | _tokenize(
        " ".join(entry.get("tags", []) or [])
    )
    if not entry_tokens:
        return 0.0
    return len(query_tokens & entry_tokens) / len(query_tokens)


def _age_days(entry: Dict[str, Any], now: datetime) -> float:
    raw = entry.get("updated_at") or entry.get("date") or entry.get("created_at")
    if not raw:
        return RECENCY_TAU_DAYS  # unknown age -> neutral decay
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return RECENCY_TAU_DAYS
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0.0, (now - ts).total_seconds() / 86400.0)


def score_entries(query: str, entries: Sequence[Dict[str, Any]], now: datetime | None = None) -> List[Tuple[float, Dict[str, Any]]]:
    """Score every entry: overlap * exp(-age_days / 30)."""
    now = now or datetime.now(timezone.utc)
    query_tokens = _tokenize(query or "")
    scored = []
    for entry in entries:
        score = _overlap(query_tokens, entry) * math.exp(-_age_days(entry, now) / RECENCY_TAU_DAYS)
        if score > 0.0:
            scored.append((score, entry))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def _render(scored: Sequence[Tuple[float, Dict[str, Any]]]) -> str:
    lines = [
        "- [conf {:.2f}] {}".format(float(entry.get("confidence", 0.0)), entry["claim"])
        for _, entry in scored
    ]
    return BLOCK_OPEN + "\n" + "\n".join(lines) + "\n" + BLOCK_CLOSE


def _truncate(scored: List[Tuple[float, Dict[str, Any]]], budget: int) -> List[Tuple[float, Dict[str, Any]]]:
    """Drop lowest-scoring entries until the rendered block fits the budget."""
    kept = list(scored)
    while kept and _estimate_tokens(_render(kept)) > budget:
        kept.pop()  # lowest score is last
    return kept


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def build_knowledge_block(query: str, k: int = 5) -> str:
    """Return the ``<knowledge>`` block for *query*, or ``""`` if nothing matches."""
    if k <= 0:
        return ""
    entries = _load_entries()
    if not entries:
        return ""
    scored = score_entries(query, entries)[:k]
    if not scored:
        return ""
    scored = _truncate(scored, kb_inject_max_tokens())
    if not scored:
        return ""
    return _render(scored)


def inject_knowledge(system_prompt: str, query: str, k: int = 5) -> str:
    """Insert the knowledge block above the task payload of *system_prompt*."""
    block = build_knowledge_block(query, k)
    if not block:
        return system_prompt
    return f"{block}\n\n{system_prompt}" if system_prompt else block


def build_system_prompt(task_payload: str, query: str, k: int = 5) -> str:
    """Compose the final system prompt: knowledge block above the task payload."""
    block = build_knowledge_block(query, k)
    if not block:
        return task_payload
    return f"{block}\n\n{task_payload}"
```