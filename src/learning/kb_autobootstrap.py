"""agentctl.kb.bootstrap — derive reusable knowledge from the task ledger.

Adds the following subcommands to the ``agentctl kb`` command group:

    agentctl kb bootstrap --since 7d [--dry-run] [--min-count 3] [--apply]
    agentctl kb review [--list] [--accept ID]... [--reject ID]... [--apply]

``bootstrap`` scans the task ledger, clusters *completed* tasks by
``(task_type, tool_sequence, entity_names)``, and emits candidate knowledge
entries as JSONL under ``knowledge/base/*.jsonl``.  Entries whose
``verified_count`` reaches ``--min-count`` (default 3) are auto-promoted to
``knowledge/curated/``; the remainder are parked in ``knowledge/proposed/``
until an operator promotes or rejects them with ``agentctl kb review``.

``--apply`` merges accepted/proposed entries into the active knowledge index
(``knowledge/index.json``) and rebuilds the embedding cache.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import difflib
import hashlib
import json
import re
import sys
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

__all__ = [
    "KBPaths",
    "PatternCluster",
    "KnowledgeEntry",
    "BootstrapReport",
    "ReviewReport",
    "run_bootstrap",
    "run_review",
    "register_kb_commands",
    "main",
]

PROVENANCE_DERIVED = "derived"
PROVENANCE_CURATED = "curated"
PROVENANCE_PROPOSED = "proposed"

SCHEMA_VERSION = 1
SIGNATURE_VERSION = "kb-sig-v1"

_COMPLETED_STATES = frozenset({"completed", "complete", "done", "success", "succeeded"})
_FAILED_STATES = frozenset({"failed", "error", "aborted", "cancelled", "canceled"})

_SINCE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$", re.IGNORECASE)
_SINCE_UNITS = {
    "s": "seconds",
    "m": "minutes",
   