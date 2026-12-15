```python
"""Post-task outcome verifier.

Runs *after* a task's success flag has been set.  The success flag only means
"the pipeline did not raise"; this module decides whether the result actually
satisfied the request.

Checks applied (task-type specific):

* ``structured``   -> schema validation of the emitted payload
* ``file``         -> non-empty + parseability checks on generated files
* everything else  -> LLM-as-judge rubric scoring 1-5

The verdict is written back onto the task record as ``quality_score`` and
``verifier_notes``.  Tasks scoring ``<= 2`` are flagged ``near_miss`` and
routed into a human review queue at ``reviews/pending.jsonl``; near-misses are
also written into the knowledge base as negative examples so that retrieval /
ranking can learn from them.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

NEAR_MISS_THRESHOLD = 2          # score <= this -> near_miss
REVIEW_QUEUE_PATH = Path("reviews/pending.jsonl")
KNOWLEDGE_BASE_PATH = Path("kb/negative_examples.jsonl")
MAX_NOTES = 4000

PARSEABLE_EXTENSIONS = {
    ".json": "json",
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".csv": "csv",
    ".tsv": "tsv",
    ".xml": "xml",
    ".toml": "toml",
    ".md": "text",
    ".txt": "text",
    ".py": "text",
}

JUDGE_RUBRIC = """You are a strict evaluator. Score the outcome of a task 1-5.

Task request:
{request}

Outcome:
{outcome}

Rubric:
  5 = fully satisfies the request; nothing material missing
  4 = satisfies the request with minor, cosmetic gaps
  3 = partially satisfies; a user would need to do follow-up work
  2 = near miss; most of the shape is right but a core requirement is unmet
  1 = does not satisfy the request at all

Respond with JSON: {{"score": <int 1-5>, "rationale": "<= 400 chars"}}
"""


# --------------------------------------------------------------------------- #
# Verdict container
# --------------------------------------------------------------------------- #

@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""
    score: Optional[int] = None          # 1-5, only for judge checks

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "check": self.name,
            "passed": self.passed,
        }
        if self.detail:
            out["detail"] = self.detail[:MAX_NOTES]
        if self.score is not None:
            out["score"] = self.score
        return out


@dataclass
class Verdict:
    quality_score: int
    verifier_notes: str
    checks: List[CheckResult] = field(default_factory=list)

    @property
    def near_miss(self) -> bool:
        return self.quality_score <= NEAR_MISS_THRESHOLD

    def as_dict(self) -> Dict[str, Any]:
        return {
            "quality_score": self.quality_score,
            "verifier_notes": self.verifier_notes,
            "checks": [c.as_dict() for c in self.checks],
        }


# --------------------------------------------------------------------------- #
# Schema validation (dependency-free, JSON-Schema subset)
# --------------------------------------------------------------------------- #

_TYPE_MAP = {
    "object": dict,
    "array": list,
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


def validate_schema(payload: Any, schema: Mapping[str, Any],
                    path: str = "$") -> List[str]:
    """Validate ``payload`` against a JSON-Schema subset.

    Supported keywords: type, required, properties, items, enum,
    minLength, maxLength, minimum, maximum, pattern, additionalProperties.
    Returns a list of human-readable error strings (empty == valid).
    """
    errors: List[str] = []

    if not isinstance(schema, Mapping):
        return errors

    expected = schema.get("type")
    if isinstance(expected, str):
        py = _TYPE_MAP.get(expected)
        if py is not None and not isinstance(payload, py):
            errors.append(f"{path}: expected type {expected}, got {type(payload).__name__}")
            return errors
    elif isinstance(expected, (list, tuple, set)):
        pys = tuple(filter(None, (_TYPE_MAP.get(t) for t in expected)))
        if pys and not isinstance(payload, pys):
            errors.append(f"{path}: expected one of {sorted(expected)}, got {type(payload).__name__}")
            return errors

    if "enum" in schema and payload not in schema["enum"]:
        errors.append(f"{path}: value {payload!r} not in enum {list(schema['enum'])}")

    if isinstance(payload, str):
        if "minLength" in schema and len(payload) < schema["minLength"]:
            errors.append(f"{path}: shorter than minLength {schema['minLength']}")
        if "maxLength" in schema and len(payload) > schema["maxLength"]:
            errors.append(f"{path}: longer than maxLength {schema['maxLength']}")
        if "pattern" in schema:
            import re
            if not re.search(schema["pattern"], payload):
                errors.append(f"{path}: does not match pattern {schema['pattern']!r}")

    if isinstance(payload, (int, float)) and not isinstance(payload, bool):
        if "minimum" in schema and payload < schema["minimum"]:
            errors.append(f"{path}: {payload} < minimum {schema['minimum']}")
        if "maximum" in schema and payload > schema["maximum"]:
            errors.append(f"{path}: {payload} > maximum {schema['maximum']}")

    if isinstance(payload, Mapping):
        for req in schema.get("required", []) or []:
            if req not in payload:
                errors.append(f"{path}: missing required field '{req}'")
        props = schema.get("properties", {}) or {}
        for key, sub in props.items():
            if key in payload:
                errors.extend(validate_schema(payload[key], sub, f"{path}.{key}"))
        if schema.get("additionalProperties") is False:
            extra = set(payload) - set(props)
            for key in sorted(extra):
                errors.append(f"{path}: unexpected field '{key}'")

    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for i, item in enumerate(payload):
                errors.extend(validate_schema(item, item_schema, f"{path}[{i}]"))

    return errors


# --------------------------------------------------------------------------- #
# Parseability
# --------------------------------------------------------------------------- #

def parse_content(path: Path) -> tuple[bool, str]:
    """Return (ok, note) for whether ``path`` contents are parseable."""
    kind = PARSEABLE_EXTENSIONS.get(path.suffix.lower(), "text")
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"{path.name}: unreadable ({exc})"

    if kind == "text":
        return (len(raw.strip()) > 0, f"{path.name}: {len(raw)} chars")

    try:
        if kind == "json":
            json.loads(raw)
        elif kind == "jsonl":
            for lineno, line in enumerate(raw.splitlines(), 1):
                line = line.strip()
                if line:
                    json.loads(line)
        elif kind in ("yaml", "yml"):
            try