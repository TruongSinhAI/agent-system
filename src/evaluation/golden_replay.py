```python
#!/usr/bin/env python3
"""Golden-task regression harness.

Subcommands
-----------
golden capture --task-id <id> --tag <name>
    Snapshot a task's *input*, *tool sequence* and *validated output* into
    ``tests/golden/<tag>.json``.

golden replay [--tag <name>] [--all] [--auto]
    Re-execute captured tasks against the current build inside a sandbox,
    normalise timestamps/IDs in both the recorded and the freshly produced
    output, diff them and append the pass/fail verdict to
    ``data/golden_results.jsonl``.

golden report regressions [--format text|json]
    Summarise the recorded pass/fail history.

``golden replay --auto`` hooks the normal task-execution path: whenever a task
completes successfully and no golden file exists for it, the harness offers to
capture one (``--yes`` to accept automatically, ``--no-auto-prompt`` to stay
quiet).
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths / constants
# --------------------------------------------------------------------------- #

ROOT = Path(os.environ.get("GOLDEN_ROOT", Path.cwd()))
GOLDEN_DIR = ROOT / "tests" / "golden"
RESULTS_FILE = ROOT / "data" / "golden_results.jsonl"
TASK_DIR = ROOT / "data" / "tasks"

GOLDEN_SCHEMA_VERSION = 1
RESULTS_SCHEMA_VERSION = 1

ENV_ENABLED = "GOLDEN_ENABLED"
ENV_RUNNER = "GOLDEN_RUNNER"          # "pkg.module:function"
ENV_SANDBOX = "GOLDEN_SANDBOX"
ENV_TAG = "GOLDEN_TAG"
ENV_TASK_ID = "GOLDEN_TASK_ID"

WORKER_FLAG = "--_golden-worker"

# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #

#: Keys whose values are inherently unstable and are