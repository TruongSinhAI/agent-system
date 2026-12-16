```python
#!/usr/bin/env python3
"""
knowledge_capture.py — automatic knowledge-capture pipeline.

Runs after every completed task:
  1. parses the task trace (input, tool calls, intermediate steps, final output,
     latency, token cost),
  2. emits a structured KB entry,
  3. appends it to knowledge/entries.jsonl, deduped on a key built from a
     normalized task_type + a hash of the tool sequence.

Also backfills the last 7 days of traces so the KB starts non-empty.

Usage:
    python knowledge_capture.py capture <trace.json>
    python knowledge_capture.py backfill [--days 7] [--traces-dir traces/]
    python knowledge_capture.py stats
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, asdict, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

KB_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
KB_FILE = KB_DIR / "entries.jsonl"
TRACE_DIR = Path(os.environ.get("TRACE_DIR", "traces"))
BACKFILL_DAYS = 7

# --------------------------------------------------------------------------
# task_type normalization
# --------------------------------------------------------------------------

# Ordered: first match wins. Each pattern is matched against the lowercased
# concatenation of the task input + the tool sequence.
TASK_TYPE_RULES: List[Tuple[str, re.Pattern]] = [
    ("code_edit",        re.compile(r"\b(edit|patch|refactor|rename|rewrite)\b")),
    ("code_search",      re.compile(r"\b(grep|rg|search|find_symbol|locate)\b")),
    ("file_read",        re.compile(r"\b(read|open|cat|view_file)\b")),
    ("test_run",         re.compile(r"\b(pytest|jest|npm test|unittest|run_tests)\b")),
    ("lint_fix",         re.compile(r"\b(lint|ruff|eslint|mypy|typecheck)\b")),
    ("build",            re.compile(r"\b(build|make|compile|webpack|cargo build)\b")),
    ("api_call",         re.compile(r"\b(http|curl|request|fetch|post|get)\b")),
    ("db_query",         re.compile(r"\b(sql|select|query|postgres|sqlite)\b")),
    ("git_op",           re.compile(r"\b(git|commit|diff|branch|merge|rebase)\b")),
    ("doc_write",        re.compile(r"\b(readme|docs?|markdown|comment)\b")),
    ("data_transform",   re.compile(r"\b(csv|json|parquet|transform|convert|merge)\b")),
    ("summarize",        re.compile(r"\b(summar|tl;dr|condense|abstract)\b")),
    ("classify",         re.compile(r"\b(classif|label|tag|categor)\b")),
    ("extract",          re.compile(r"\b(extract|parse|scrape|scrap)\b")),
    ("shell_cmd",        re.compile(r"\b(bash|shell|exec|run_cmd|subprocess)\b")),
]

TASK_TYPE_FALLBACK = "general"

# Tool names that carry no signal about strategy; excluded from the sequence hash.
NOISE_TOOLS = {"note", "log", "think", "noop", "sleep"}


def normalize_task_type(input_text: str, tools: Iterable[str]) -> str:
    """Map a raw task input + tool sequence onto a stable task_type label."""
    hay = " ".join([input_text or ""] + list(tools)).lower()
    for label, pattern in TASK_TYPE_RULES:
        if pattern.search(hay):
            return label
    return TASK_TYPE_FALLBACK


def tool_sequence_hash(tools: Iterable[str]) -> str:
    """Stable 12-char hash of the (deduped, noise-filtered) tool sequence."""
    seq: List[str] = []
    for t in tools:
        t = (t or "").strip().lower()
        if not t or t in NOISE_TOOLS:
            continue
        if not seq or seq[-1] != t:      # collapse immediate repeats
            seq.append(t)
    joined = ">".join(seq) or "<none>"
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:12]


def dedupe_key(task_type: str, tools: Iterable[str]) -> str:
    """Dedupe key = normalized task_type + tool-sequence hash."""
    return f"{task_type}:{tool_sequence_hash(tools)}"


# --------------------------------------------------------------------------
# KB entry
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    id: str
    task_type: str
    trigger_signature: str
    winning_strategy: str
    tools_used: List[str]
    duration_ms: int
    token_cost: int
    created_at: str
    times_reused: int = 0
    success_count: int = 0
    # bookkeeping (not part of the required schema, kept for dedupe/debug)
    dedupe_key: str = field(default="", repr=False)

    def to_json(self) -> str:
        d = asdict(self)
        d.pop("dedupe_key", None)
        return json.dumps(d, ensure_ascii=False, sort_keys=True)


def _trigger_signature(task_input: str) -> str:
    """Normalized, truncated signature of the task input used for retrieval."""
    s = re.sub(r"\s+", " ", (task_input or "").strip().lower())
    s = re.sub(r"[^a-z0-9 _\-/.]", "", s)
    return s[:180]


def _winning_strategy(steps: List[Dict[str, Any]], final_output: str) -> str:
    """
    Pick the strategy that produced the accepted result.

    Heuristic: the last successful step chain before the final output; if the
    trace records an explicit `chosen`/`accepted` marker, use it.
    """
    for st in steps:
        if st.get("accepted") or st.get("chosen"):
            return str(st.get("strategy") or st.get("name") or "explicit_choice")
    ok = [s for s in steps if s.get("ok", True)]
    if ok:
        last = ok[-1]
        name = last.get("tool") or last.get("name") or "unknown"
        return f"{name}_then_finalize"
    if final_output:
        return "direct_answer"
    return "no_strategy"


def build_entry(trace: Dict[str, Any]) -> KBEntry:
    """Parse one raw task trace into a structured KB entry."""
    task_input = str(trace.get("input") or trace.get("prompt") or "")
    tool_calls = [
        str(c.get("tool") or c.get("name") or "")
        for c in (trace.get("tool_calls") or [])
    ]
    tool_calls = [t for t in tool_calls if t]
    steps = trace.get("steps") or trace.get("intermediate_steps") or []
    final_output = str(trace.get("final_output") or trace.get("output") or "")

    latency_ms = trace.get("latency_ms")
    if latency_ms is None:
        latency_ms = int(float(trace.get("latency", 0)) * 1000)
    token_cost = int(
        trace.get("token_cost")
        or trace.get("tokens")
        or (trace.get("usage") or {}).get("total_tokens", 0)
        or 0
    )

    ttype = normalize_task_type(task_input, tool_calls)
    created = trace.get("created_at") or trace.get("ts")
    if not created:
        created = datetime.now(timezone.utc).isoformat()

    return KBEntry(
        id=trace.get("id") or f"kb_{uuid.uuid4().hex[:12]}",
        task_type=ttype,
        trigger_signature=_trigger_signature(task_input),
        winning_strategy=_winning_strategy(steps, final_output),
        tools_used=tool_calls,
        duration_ms=int(latency_ms),
        token_cost=token_cost,
        created_at=str(created),
        times_reused=0,
        success_count=1 if trace.get("success", True) else 0,
        dedupe_key=dedupe_key(ttype, tool_calls),
    )


# --------------------------------------------------------------------------
# store (append-only jsonl + in-memory dedupe index)
# --------------------------------------------------------------------------

class KBStore:
    def __init__(self, path: Path = KB_FILE):
        self.path