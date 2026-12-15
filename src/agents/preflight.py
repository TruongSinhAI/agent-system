"""Knowledge-base wiring for the agent execution path.

Before a task is dispatched we look up the knowledge base for the task type,
inject the winning action sequence plus known pitfalls into the prompt as a
PLAYBOOK block, and record the entry IDs that were actually injected on the
trace as ``kb_hits`` so retrieval quality can be measured and low-yield
entries pruned.  Lookups are memoised in ``cache/kb_lookup.json`` with a
one-hour TTL so the KB never sits on the hot path.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_CACHE_PATH = os.path.join("cache", "kb_lookup.json")
KB_CACHE_TTL_SECONDS = 60 * 60  # 1h
KB_TOP_K = 3

_PLAYBOOK_HEADER = "PLAYBOOK"


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------
def _read_cache() -> Dict[str, Any]:
    if not os.path.exists(KB_CACHE_PATH):
        return {}
    try:
        with open(KB_CACHE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(cache: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(KB_CACHE_PATH) or ".", exist_ok=True)
    tmp = KB_CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cache, fh, indent=2, sort_keys=True)
    os.replace(tmp, KB_CACHE_PATH)


def _cache_get(task_type: str, top_k: int) -> Optional[List[Dict[str, Any]]]:
    entry = _read_cache().get(task_type)
    if not isinstance(entry, dict):
        return None
    if entry.get("top_k") != top_k:
        return None
    expires_at = entry.get("expires_at", 0)
    if time.time() >= expires_at:
        return None
    hits = entry.get("hits")
    return hits if isinstance(hits, list) else None


def _cache_set(task_type: str, top_k: int, hits: Sequence[Dict[str, Any]]) -> None:
    cache = _read_cache()
    cache[task_type] = {
        "top_k": top_k,
        "hits": list(hits),
        "expires_at": time.time() + KB_CACHE_TTL_SECONDS,
    }
    _write_cache(cache)


# --------------------------------------------------------------------------
# retrieval
# --------------------------------------------------------------------------
def retrieve_knowledge(
    task_type: str,
    top_k: int = KB_TOP_K,
    kb: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Return up to ``top_k`` knowledge entries for ``task_type``.

    Served from ``cache/kb_lookup.json`` when the entry is younger than the
    TTL, otherwise delegated to the backing store and re-cached.
    """
    cached = _cache_get(task_type, top_k)
    if cached is not None:
        return cached

    hits = _query_kb(task_type, top_k, kb) or []
    _cache_set(task_type, top_k, hits)
    return hits


def _query_kb(
    task_type: str,
    top_k: int,
    kb: Optional[Any],
) -> List[Dict[str, Any]]:
    if kb is None:
        return []
    if hasattr(kb, "retrieve"):
        return list(kb.retrieve(task_type, top_k=top_k) or [])
    if hasattr(kb, "search"):
        return list(kb.search(task_type, limit=top_k) or [])
    return []


# --------------------------------------------------------------------------
# prompt injection
# --------------------------------------------------------------------------
def build_playbook_block(entries: Iterable[Dict[str, Any]]) -> Optional[str]:
    """Render entries as a PLAYBOOK block: winning action sequence + pitfalls."""
    lines: List[str] = []
    for entry in entries:
        if not entry:
            continue
        sequence = entry.get("action_sequence") or entry.get("winning_actions") or []
        pitfalls = entry.get("pitfalls") or entry.get("known_pitfalls") or []
        if sequence:
            lines.append("ACTIONS: " + " -> ".join(str(step) for step in sequence))
        if pitfalls:
            lines.append("PITFALLS: " + "; ".join(str(p) for p in pitfalls))
    if not lines:
        return None
    return _PLAYBOOK_HEADER + "\n" + "\n".join(lines) + "\n" + _PLAYBOOK_HEADER


def inject_playbook(prompt: str, block: Optional[str]) -> str:
    if not block:
        return prompt
    return prompt.rstrip("\n") + "\n\n" + block


# --------------------------------------------------------------------------
# execution path
# --------------------------------------------------------------------------
def dispatch_task(
    task: Dict[str, Any],
    prompt: str,
    kb: Optional[Any] = None,
    trace: Optional[Dict[str, Any]] = None,
    top_k: int = KB_TOP_K,
) -> Dict[str, Any]:
    """Retrieve KB hits for the task, inject the PLAYBOOK, log ``kb_hits``."""
    task_type = task.get("task_type") or task.get("type") or "unknown"
    entries = retrieve_knowledge(task_type, top_k=top_k, kb=kb)

    kb_hits = [e.get("id") for e in entries if e.get("id") is not None]
    enriched = inject_playbook(prompt, build_playbook_block(entries))

    if trace is None:
        trace = {}
    trace["kb_hits"] = kb_hits
    trace.setdefault("kb_task_type", task_type)

    return {"prompt": enriched, "trace": trace, "kb_hits": kb_hits}