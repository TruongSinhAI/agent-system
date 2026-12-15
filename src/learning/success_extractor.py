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
