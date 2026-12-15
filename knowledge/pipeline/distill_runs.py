```python
#!/usr/bin/env python3
"""
Nightly distillation job.

Reads the task-execution log (roughly 354 tasks/day), normalises every run into
a structured record, clusters the records by `task_signature`, and promotes the
clusters that are stable enough to become reusable playbooks into the knowledge
base at `knowledge/entries/approved_patterns.md`.

Record schema (one per task execution):

    {
      "task_signature": str,   # stable identity of the task shape
      "tools_invoked":  [str], # ordered list of tools the run touched
      "params_hash":    str,   # sha256[:16] of the canonicalised params
      "duration_ms":    int,
      "outcome":        str,   # success | failure | retry | timeout | unknown
      "retry_count":    int,
      "notes":          str
    }

Promotion rule:

    cluster size n >= --min-cluster-size (default 3)
    AND success_rate >= --min-success-rate (default 0.95)

Promoted clusters are rendered as playbooks with a *canonical* parameter set
(the most frequent parameter set among successful runs, ties broken
deterministically).

Idempotency:

    key = sha256(f"{date}|{task_signature}")[:16]

The key is (a) written as an HTML marker inside the generated markdown block and
(b) recorded in a ledger file. Re-running the job for the same date never
duplicates entries: blocks whose marker is already present in the target file,
or whose key is already in the ledger, are skipped.

Usage:

    python scripts/nightly_distill.py --date 2026-01-01
    python scripts/nightly_distill.py --dry-run --date 2026-01-01
    python scripts/nightly_distill.py --log-path logs/tasks-2026-01-01.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime