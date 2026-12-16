```python
#!/usr/bin/env python3
"""Post-execution verifier.

Runs after every task and scores the result 0-100 instead of a binary
pass/fail. Emits a `confidence` field per task and routes anything below
70 to the `quarantine/` queue with a re-run suggestion.

Checks performed:
  1. schema      - output matches the task's declared schema/exit-code contract
  2. references  - referenced files/URLs/records actually exist
  3. length      - output length and non-emptiness above task-type floor
  4. placeholders- no placeholder strings ('TODO', 'lorem', '...')

Usage:
    verify <task.json> [<task.json> ...]
    verify --report            # lowest-confidence 20 tasks of the day
    verify --report --limit 50
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

QUARANTINE_DIR = Path(os.environ.get("VERIFY_QUARANTINE", "quarantine"))
RUNS_DIR = Path(os.environ.get("VERIFY_RUNS", ".verify/runs"))
CONFIDENCE_FLOOR = 70
REPORT_LIMIT = 20

WEIGHTS = {
    "schema": 35,
    "references": 25,
    "length": 20,
    "placeholders": 20,
}

PLACEHOLDERS = ("TODO", "lorem", "...", "FIXME", "TBD", "XXX")

# Minimum non-empty output length per task type (characters).
LENGTH_FLOORS = {
    "default": 40,
    "summary": 80,
    "answer": 20,
    "list": 10,
    "code": 60,
    "diff": 20,
    "report": 200,
    "json": 2,
    "csv": 2,
}

# Exit-code contract: task may declare `exit_code` or `exit_codes`.
DEFAULT_EXIT_CODES = (0,)

# Reference extraction patterns.
FILE_REF = re.compile(r"(?:^|\s)((?:\.{0,2}/)?[\w./-]+\.(?:json|yaml|yml|csv|tsv|md|txt|py|sql|png|jpg|pdf))\b")
URL_REF = re.compile(r"https?://[^\s'\"<>)]+")
RECORD_REF = re.compile(r"\b(?:rec|record|id|row)[:=]\s*([\w-]+)", re.IGNORECASE)


# --------------------------------------------------------------------------
# Result container
# --------------------------------------------------------------------------

@dataclass
class Check:
    name: str
    passed: bool
    score: float          # 0.0 - 1.0 of the check's weight
    detail: str = ""


@dataclass
class Verdict:
    task_id: str
    confidence: int
    checks: List[Check] = field(default_factory=list)
    quarantined: bool = False
    rerun_suggestion: str = ""
    scored_at: str = field(default_factory=lambda: datetime.utcnow().isoformat() + "Z")

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d


# --------------------------------------------------------------------------
# Check 1: schema / exit-code contract
# --------------------------------------------------------------------------

def check_schema(task: Dict[str, Any], result: Dict[str, Any]) -> Check:
    """Output must satisfy the declared schema and exit-code contract."""
    problems: List[str] = []

    exit_codes = tuple(result.get("exit_codes") or result.get("exit_code")
                       or task.get("exit_codes") or task.get("exit_code")
                       or DEFAULT_EXIT_CODES)
    if isinstance(exit_codes, int):
        exit_codes = (exit_codes,)
    actual_exit = result.get("exit_code")
    if actual_exit is not None and actual_exit not in exit_codes:
        problems.append(f"exit_code {actual_exit} not in {list(exit_codes)}")

    schema = task.get("schema") or result.get("schema")
    if schema:
        ok, msg = _validate(result.get("output"), schema)
        if not ok:
            problems.append(msg)
    elif "output" not in result:
        problems.append("missing 'output'")

    if not problems:
        return Check("schema", True, 1.0)
    # Partial credit if only the exit code was wrong.
    score = 0.5 if len(problems) == 1 and problems[0].startswith("exit_code") else 0.0
    return Check("schema", not problems, score, "; ".join(problems))


def _validate(value: Any, schema: Dict[str, Any], path: str = "$") -> Tuple[bool, str]:
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            return False, f"{path}: expected object"
        for key, sub in (schema.get("properties") or {}).items():
            if key not in value:
                return False, f"{path}.{key}: missing"
            ok, msg = _validate(value[key], sub, f"{path}.{key}")
            if not ok:
                return False, msg
        return True, ""
    if t == "array":
        if not isinstance(value, list):
            return False, f"{path}: expected array"
        item = schema.get("items")
        if item:
            for i, v in enumerate(value):
                ok, msg = _validate(v, item, f"{path}[{i}]")
                if not ok:
                    return False, msg
        return True, ""
    if t == "string":
        if not isinstance(value, str):
            return False, f"{path}: expected string"
        return True, ""
    if t in ("number", "integer"):
        if not isinstance(value, (int, float)):
            return False, f"{path}: expected {t}"
        return True, ""
    if t == "boolean":
        if not isinstance(value, bool):
            return False, f"{path}: expected boolean"
        return True, ""
    return True, ""


# --------------------------------------------------------------------------
# Check 2: referenced files / URLs / records exist
# --------------------------------------------------------------------------

def check_references(task: Dict[str, Any], result: Dict[str, Any]) -> Check:
    text = _as_text(result.get("output"))
    refs: List[Tuple[str, str]] = []

    for m in FILE_REF.finditer(text):
        refs.append(("file", m.group(1)))
    for m in URL_REF.finditer(text):
        refs.append(("url", m.group(0)))
    for m in RECORD_REF.finditer(text):
        refs.append(("record", m.group(1)))

    if not refs:
        return Check("references", True, 1.0, "no references declared")

    missing: List[str] = []
    checked = 0
    for kind, ref in refs:
        if kind == "file":
            checked += 1
            if not Path(ref).exists():
                missing.append(f"file {ref}")
        elif kind == "url":
            checked += 1
            if not _url_alive(ref):
                missing.append(f"url {ref}")
        else:
            checked += 1
            if not _record_exists(ref, task, result):
                missing.append(f"record {ref}")

    if not missing:
        return Check("references", True, 1.0, f"{checked} reference(s) resolved")
    ratio = max(0.0, 1.0 - len(missing) / max(1, checked))
    return Check("references", False, ratio, "missing: " + ", ".join(missing[:5]))


def _url_alive(url: str, timeout: float = 5.0) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return False
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except Exception:
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout)