"""success_distillation.py

Post-task "success distillation" hook and the procedure knowledge base (KB).

Every task run that finishes with ``status == "success"`` is offered to
:class:`SuccessDistillationHook`. The hook extracts a reusable *procedure*
from the run::

    task_signature, input_features, winning_plan, tool_call_sequence,
    duration, token_cost

and distills it into a structured entry under ``kb/entries/procedures/*.json``
using the schema documented in :data:`PROCEDURE_SCHEMA`:

    {
      "id":              str,   # stable, derived from signature_hash
      "signature_hash":  str,   # 32 hex chars, dedupe key
      "intent":          str,
      "plan_steps":      [str],
      "tools_used":      [str],
      "avg_duration_ms": float,
      "avg_tokens":      float,
      "confidence":      float, # 0.0 .. 1.0
      "last_used":       str,   # ISO-8601 UTC
      "use_count":       int
    }

Deduplication is by ``signature_hash``: a matching entry is **updated in place**
(``use_count += 1``, rolling averages for duration/tokens, refreshed
``last_used``/``confidence``) instead of being appended as a new file.

A run can also be promoted manually with the ``kb promote`` CLI command::

    kb promote --run-id 2f9c1a --kb-dir kb
    kb promote --from-json run.json --kb-dir kb --intent "rebuild docs"
    kb promote --signature "render chart from csv" --plan "load,plot,save"

:class:`SuccessPatternExtractor` sits on top of the hook and closes the
"all learning capacity is idle" gap: it batches successful traces and runs at
end-of-day **or** after every ``N = 10`` successful tasks, whichever comes
first. Each batch is distilled into KB entries carrying::

    {task_type, prompt_template, tools_used, key_parameters, duration, outcome}

Entries are deduplicated by *task-type hash* (not by full signature), and the
KB accepts at most ``3`` entries per task type per UTC day, so the KB grows
with signal rather than noise.

"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

__all__ = [
    "SuccessDistillationHook",
    "ProcedureKB",
    "DistilledObservation",
    "observe_run",
    "derive_signature_hash",
    "SuccessPatternExtractor",
    "SuccessPattern",
    "SUCCESS_PATTERN_SCHEMA",
]


# ---------------------------------------------------------------------------
# Success pattern schema
# ---------------------------------------------------------------------------

SUCCESS_PATTERN_SCHEMA: Dict[str, str] = {
    "id": "str, stable, derived from task_type_hash + day bucket",
    "task_type_hash": "str, 32 hex chars, dedupe key",
    "task_type": "str, normalised human-readable task type",
    "prompt_template": "str, prompt with variable slots masked",
    "tools_used": "[str], ordered, de-duplicated tool names",
    "key_parameters": "dict, scalar-only parameters that varied least",
    "duration": "float, wall-clock seconds for the winning trace",
    "outcome": "str, always 'success' for distilled entries",
    "day": "str, YYYY-MM-DD UTC bucket used for the per-day cap",
    "observed_at": "str, ISO-8601 UTC",
}

#: How many successful tasks trigger an early flush.
DEFAULT_BATCH_SIZE = 10

#: Hard ceiling on distilled entries per task type per UTC day.
DEFAULT_MAX_PER_TASK_TYPE_PER_DAY = 3

#: Rolling-average weight for duration/outcome aggregation.
_PATTERN_ALPHA = 0.3


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalise(text: str) -> str:
    """Fold unicode, strip punctuation runs and collapse whitespace."""
    text = unicodedata.normalize("NFKC", str(text or ""))
    text = text.lower()
    text = re.sub(r"[^0-9a-z]+", " ", text)
    return " ".join(text.split())


def _task_type_hash(task_type: str) -> str:
    """Stable 32-hex dedupe key for a task type."""
    return hashlib.sha256(_normalise(task_type).encode("utf-8")).hexdigest()[:32]


_SLOT_RE = re.compile(r"\{([a-Za-z_][A-Za-z0-9_.]*)\}")


def _mask_prompt(prompt: str) -> str:
    """Turn a concrete prompt into a reusable template by masking slots."""
    text = str(prompt or "")
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?\b", "{timestamp}", text)
    text = re.sub(r"\b[0-9a-f]{8,}\b", "{id}", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "{n}", text)
    return _SLOT_RE.sub(lambda m: "{" + m.group(1) + "}", text).strip()


def _scalar_params(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool)) or value is None


def _key_parameters(features: Mapping[str, Any]) -> Dict[str, Any]:
    """Keep only scalar, short parameters - the ones worth replaying."""
    out: Dict[str, Any] = {}
    for key, value in sorted(features.items()):
        if not _scalar_params(value):
            continue
        if isinstance(value, str) and len(value) > 120:
            continue
        out[str(key)] = value
        if len(out) >= 8:
            break
    return out


@dataclass
class SuccessPattern:
    """One distilled success pattern, ready to be written to the KB."""

    task_type: str
    prompt_template: str
    tools_used: List[str] = field(default_factory=list)
    key_parameters: Dict[str, Any] = field(default_factory=dict)
    duration: float = 0.0
    outcome: str = "success"
    task_type_hash: str = ""
    day: str = ""
    observed_at: str = ""

    def __post_init__(self) -> None:
        if not self.task_type_hash:
            self.task_type_hash = _task_type_hash(self.task_type)

    def to_entry(self) -> Dict[str, Any]:
        return {
            "id": f"{self.task_type_hash}-{self.day}",
            "task_type_hash": self.task_type_hash,
            "task_type": self.task_type,
            "prompt_template":