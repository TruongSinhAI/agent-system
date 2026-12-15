#!/usr/bin/env python3
"""kb-bootstrap -- seed the knowledge base by mining the historical task execution log.

Registered as the ``kb-bootstrap`` CLI command::

    kb-bootstrap [--dry-run] [--min-occurrences N] [--from-failures] [...]

What it does
------------
1. Reads the existing execution log (447 recorded tasks by default; the file
   may grow) and clusters *successful* task traces by
   ``(task_type, tool_sequence, input_signature)``.
2. For every cluster with ``>= --min-occurrences`` (default 5) occurrences, the
   highest-scoring trace is promoted to a canonical **playbook** entry carrying
   the trigger pattern, the ordered steps, the tools used and the observed
   duration.
3. Entries are written to ``knowledge/playbooks/*.json`` using the schema::

       {
         "id": "pb-<slug>-<hash>",
         "trigger": {...},
         "steps": [...],
         "tools": [...],
         "avg_duration_ms": 0,
         "success_count": 0,
         "sample_task_ids": [...],
         "created_from": "auto-mined",
         "confidence": "low|medium|high"
       }

4. ``--from-failures`` flips the same pipeline onto failed tasks and emits
   **anti-pattern** entries (same schema, ``knowledge/anti_patterns/*.json``)
   once failures exist in the log.
5. ``--dry-run`` previews the entries on stdout without touching the filesystem.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_LOG_PATHS = (
    "logs/executions.jsonl",
    "logs/execution_log.jsonl",
    "logs/tasks.jsonl",
    "knowledge/../logs/executions.json",
    "executions.jsonl",
)
DEFAULT_KB_DIR = "knowledge"
DEFAULT_MIN_OCCURRENCES = 5
DEFAULT_MAX_SAMPLES = 10
SUCCESS_STATES = {"success", "succeeded", "ok