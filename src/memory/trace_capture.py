```python
"""Success-trace capture for the task executor.

Adds a trace hook that fires on *every* completed task (successes included,
not only failures) and persists a structured record to::

    knowledge/episodes/<YYYY-MM-DD>/<task_id>.json

The record contains: task_type, normalized prompt hash, the ordered list of
tool/API calls made during the task, latency_ms, token_count, and a
fingerprint of the final output.

The existing task executor is wrapped by the :class:`TraceCapture` context
manager, so no call site needs to change::

    with TraceCapture():
        result = executor.run(task)

CLI: ``--capture-rate`` (default ``1.0``) samples which completed tasks are
persisted. All string fields pass through a PII redaction regex pass before
being written to disk.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as _dt
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

EPISODE_ROOT = Path(os.environ.get("EPISODE_ROOT", "knowledge/episodes"))
SCHEMA_VERSION = 1


# --------------------------------------------------------------------------
# PII redaction
# --------------------------------------------------------------------------

_PII_PATTERNS: List[tuple[str, re.Pattern[str]]] = [
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("phone", re.compile(r"\b(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("credit_card", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
    ("ipv4", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("url_query_token", re.compile(r"([?&](?:token|key|sig|secret|password)=[^&\s]+)", re.IGNORECASE)),
    ("bearer", re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/-]+=*", re.IGNORECASE)),
    ("aws_key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
]


def redact_pii(value: str) -> str:
    """Apply the PII regex pass to a single string."""
    out = value
    for _, pattern in _PII_PATTERNS:
        out = pattern.sub(lambda m: _mask(m), out)
    return out


def _mask(match: re.Match[str]) -> str:
    if match.lastindex:  # keep the key, mask the value (e.g. ?token=...)
        head, _, _ = match.group(1).partition("=")
        return f"{head}=***"
    text = match.group(0)
    if "@" in text:
        local, _, domain = text.partition("@")
        return f"{local[:1]}***@{domain}"
    if len(text) <= 4:
        return "*" * len(text)
    return f"{text[:2]}{'*' * (len(text) - 4)}{text[-2:]}"


def redact_tree(node: Any) -> Any:
    """Recursively redact every string field in a structured record."""
    if isinstance(node, str):
        return redact_pii(node)
    if isinstance(node, Mapping):
        return {k: redact_tree(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [redact_tree(v) for v in node]
    return node


# --------------------------------------------------------------------------
# Normalization / hashing helpers
# --------------------------------------------------------------------------

_WS = re.compile(r"\s+")


def normalize_prompt(prompt: str) -> str:
    """Lowercase, collapse whitespace, strip trailing punctuation."""
    text = _WS.sub(" ", (prompt or "").strip().lower())
    return text.rstrip(" .!?")


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(normalize_prompt(prompt).encode("utf-8")).hexdigest()[:16]


def output_fingerprint(output: Any) -> str:
    payload = json.dumps(output, sort_keys=True, default=str) if not isinstance(output, str) else output
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------
# Trace record
# --------------------------------------------------------------------------


@dataclass
class ToolCall:
    name: str
    args: Dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    ok: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq_order": None,  # filled in at serialization time
            "name": self.name,
            "args": self.args,
            "latency_ms": self.latency_ms,
            "ok": self.ok,
        }


@dataclass
class TraceRecord:
    task_id: str
    task_type: str
    prompt_hash: str
    calls: List[ToolCall]
    latency_ms: int
    token_count: int
    output_fp: str
    status: str = "success"
    captured_at: str = field(
        default_factory=lambda: _dt.datetime.now(_dt.timezone.utc).isoformat()
    )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "task_id": self.task_id,
            "task_type": self.task_type,
            "prompt_hash": self.prompt_hash,
            "tool_calls": [
                {**c.to_dict(), "seq_order": i} for i, c in enumerate(self.calls)
            ],
            "latency_ms": self.latency_ms,
            "token_count": self.token_count,
            "output_fingerprint": self.output_fp,
            "status": self.status,
            "captured_at": self.captured_at,
        }


# --------------------------------------------------------------------------
# TraceCapture context manager
# --------------------------------------------------------------------------


class TraceCapture:
    """Context manager that wraps the task executor and captures a trace.

    Usage (no call-site changes required)::

        with TraceCapture(capture_rate=0.5):
            executor.run(task)

    Every completed task -- success or failure -- produces a record. Sampling
    is applied via ``capture_rate`` (float in [0, 1], default 1.0).
    """

    def __init__(
        self,
        capture_rate: float = 1.0,
        root: Path | str = EPISODE_ROOT,
        seed: Optional[int] = None,
        on_error: Callable[[BaseException], None] | None = None,
    ) -> None:
        if not 0.0 <= capture_rate <= 1.0:
            raise ValueError("capture_rate must be within [0.0, 1.0]")
        self.capture_rate = capture_rate
        self.root = Path(root)
        self._rng = uuid.UUID(int=seed) if seed is not None else None
        self.on_error = on_error
        self._stack: List[_ActiveTrace] = []

    # -- sampling ---------------------------------------------------------
    def _sampled(self, task_id: str) -> bool:
        if self.capture_rate >= 1.0:
            return True
        if self.capture_rate <= 0.0:
            return False
        digest = hashlib.sha256(f"{task_id}:{self.capture_rate}".encode()).digest()
        return int.from_bytes(digest[:8], "big