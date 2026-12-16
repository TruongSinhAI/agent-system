#!/usr/bin/env python3
"""
kb seed — bootstrap the knowledge base from historical task traces.

Walks the last N days of task logs, groups traces by *task-type signature*
(normalized prompt template + ordered tool sequence), and emits one knowledge
base entry per distinct signature.

Entry shape:
    {
      "signature":        "<sha256 hex>",
      "canonical_prompt": "<normalized prompt template>",
      "tool_sequence":    ["tool_a", "tool_b", ...],
      "avg_latency_ms":   1234.5,
      "avg_tokens":       812.3,
      "params_used":      ["repo", "branch", ...],
      "last_success_ts":  "2024-05-11T09:12:44Z",
      "sample_count":     37
    }

Deduplication is by signature hash: sha256(normalized_template + canonical tool
list). Entries are written to knowledge/entries/<signature>.json and registered
in knowledge/index.json.

CLI:
    kb seed --days 30 --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence

# --------------------------------------------------------------------------- #
# Paths / defaults
# --------------------------------------------------------------------------- #

DEFAULT_DAYS = 30
LOG_DIR = Path(os.environ.get("KB_LOG_DIR", "logs"))
KB_DIR = Path(os.environ.get("KB_DIR", "knowledge"))
ENTRIES_DIR = KB_DIR / "entries"
INDEX_FILE = KB_DIR / "index.json"
INDEX_VERSION = 1
SIGNATURE_SEP = "\x1f"  # unit separator: cannot occur in normalized text

# --------------------------------------------------------------------------- #
# Prompt normalization
# --------------------------------------------------------------------------- #

_PATTERNS: List[tuple[str, re.Pattern]] = [
    ("uuid", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
    ("iso_ts", re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?"
                          r"(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")),
    ("date", re.compile(r"\b\d{4}-\d{2}-\d{2}\b")),
    ("time", re.compile(r"\b\d{2}:\d{2}(?::\d{2})?\b")),
    ("hash", re.compile(r"\b(?:[0-9a-fA-F]{12,40}|[0-9a-f]{7,8})\b")),
    ("sha", re.compile(r"\bsha256:[0-9a-fA-F]+\b")),
    ("url", re.compile(r"\bhttps?://[^\s'\"<>]+")),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")),
    ("path", re.compile(r"(?:/|~|\./|\.\./)[\w./~+-]+")),
    ("winpath", re.compile(r"\b[A-Za-z]:\\[^\s'\"<>]+")),
    ("quoted", re.compile(r"\"[^\"]{2,}\"|'[^']{2,}'")),
    ("num", re.compile(r"\b\d+(?:\.\d+)?\b")),
]

_PARAM_PATTERNS = [
    re.compile(r"\{\{\s*([\w.]+)\s*\}\}"),
    re.compile(r"\{\s*([\w.]+)\s*\}"),
    re.compile(r"\$\{([\w.]+)\}"),
    re.compile(r"\$([\w.]+)"),
    re.compile(r"<([\w.]+)>"),
    re.compile(r"(?:^|[\s,])([\w.]+)\s*=\s*"),
]


def normalize_prompt(prompt: str) -> str:
    """Strip instance-specific values from a prompt, leaving a reusable template."""
    text = prompt or ""
    for placeholder, pattern in _PATTERNS:
        text = pattern.sub("{" + placeholder + "}", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


def extract_params(prompt: str) -> List[str]:
    """Collect placeholder / key names referenced by a prompt."""
    found = set()
    for pattern in _PARAM_PATTERNS:
        for match in pattern.finditer(prompt or ""):
            name = match.group(1)
            if name and not name.isdigit():
                found.add(name)
    return sorted(found)


# --------------------------------------------------------------------------- #
# Trace model
# --------------------------------------------------------------------------- #

@dataclass
class Trace:
    ts: datetime
    prompt: str
    tools: List[str]
    latency_ms: Optional[float] = None
    tokens: Optional[int] = None
    params: List[str] = field(default_factory=list)
    success: bool = True
    source: str = ""


@dataclass
class Group:
    signature: str
    canonical_prompt: str
    tool_sequence: List[str]
    latencies: List[float] = field(default_factory=list)
    tokens: List[int] = field(default_factory=list)
    params: set = field(default_factory=set)
    last_success_ts: Optional[datetime] = None
    sample_count: int = 0


# --------------------------------------------------------------------------- #
# Signature
# --------------------------------------------------------------------------- #

