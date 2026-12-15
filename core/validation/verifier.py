```python
#!/usr/bin/env python3
"""
verifier.py — Layered output verifier for autonomous task execution.

Runs AFTER every task completes and grades the result independently of the
agent that produced it. Four layers:

  L1  contract   — schema / output-spec conformance (hard gate)
  L2  executable — sandboxed run of emitted code + unit assertions (hard gate)
  L3  judge      — LLM-as-judge rubric scoring 1-5 for open-ended output
  L4  grounding  — retrieval-grounding check; flags claims with no supporting
                   KB / source citation

Emits a per-task `quality_score` (1.0-5.0) and a daily `verified_success_rate`.

`--strict` mode routes any task scoring < STRICT_RETRY_THRESHOLD (3.0) to a
retry queue with the rubric feedback appended to the original prompt.

Usage:
    python verifier.py verify --tasks tasks.jsonl --strict \
        --report report.json --metrics metrics.jsonl

    python verifier.py summarize --metrics metrics.jsonl

No third-party dependencies. The judge is pluggable: supply any callable
`complete(prompt) -> str`; an OpenAI-compatible HTTP client and a
deterministic heuristic fallback are included.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

RUBRIC_MIN = 1
RUBRIC_MAX = 5
DEFAULT_PASS_THRESHOLD = 4.0          # >= this score counts as "verified"
STRICT_RETRY_THRESHOLD = 3.0          # --strict routes anything below this
HARD_FAIL_CAP = 2.0                   # hard-gate failure caps quality_score
DEFAULT_SANDBOX_TIMEOUT = 20          # seconds
DEFAULT_SANDBOX_MEMORY_MB = 512

LAYER_CONTRACT = "contract"
LAYER_EXECUTABLE = "executable"
LAYER_JUDGE =