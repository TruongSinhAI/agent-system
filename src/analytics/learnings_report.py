# Learnings Digest Generator

`report learnings` — aggregates daily task activity into a Markdown digest with task volume by type, success / near-miss rates, repeated task-signature candidates (recipe or template seeds), newly added knowledge entries, and knowledge-coverage gaps.

```python
"""
report/learnings.py
===================

Daily learnings digest generator + CLI command:

    report learnings [--date today|yesterday|YYYY-MM-DD] [options]

Aggregates, for the target day:

  * task volume by type
  * success rate, near-miss rate, failure rate
  * top N (default 5) repeated task signatures -- candidates for a reusable
    recipe or template
  * knowledge entries added that day
  * knowledge-coverage gaps -- task volume is high but no matching KB entry
    exists

Output is Markdown, printed to stdout and optionally appended to
``reports/learnings/YYYY-MM-DD.md``.

No third-party dependencies. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import textwrap
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_CONFIG: Dict[str, Any] = {
    # Where tasks / knowledge live.
    "data_dir": "data",
    "report_dir": "reports/learnings",
    # Task classification.
    "success_statuses": {"success", "succeeded", "done", "completed", "ok", "pass"},
    "near_miss_statuses": {
        "near_miss", "near-miss", "nearmiss", "partial", "partial_success",
        "degraded", "recovered", "retry_success",
    },
    "failure_statuses": {"failure", "failed", "error", "aborted", "cancelled", "timeout"},
    "success_score_min": 0.8,      # outcome score fallback classification
    "near_miss_score_min": 0.4,
    # Signature / recipe detection.
    "top_signatures": 