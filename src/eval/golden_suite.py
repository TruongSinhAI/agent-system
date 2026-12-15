#!/usr/bin/env python3
"""cli/eval.py — regression evaluation harness for the agent.

The system previously had no negative signal: prompts, tools and models could
change without any measurable consequence.  This module manufactures one.

Subcommands
-----------
run      Execute the golden suite (``--suite golden``, ~30 curated tasks, one
         per task_type, seeded from the top ``reuse_count`` KB entries) against
         the *current* agent/prompt/tool configuration inside a sandbox, score
         every task against rubric assertions, compare output structure,
         tool-call sequence, latency and token cost against the stored baseline
         in ``eval/baselines.json`` and exit non-zero when any task (or the
         suite) regresses by more than ``--threshold`` (default 20%).
diff     Compare the newest run against the stored baseline (``--last``).
report   Render a human/machine readable report from result or baseline files.
harvest  Mine observed failure reports and append them to the golden set so the
         suite grows from real edge cases instead of imagination.
ci       Emit the CI wiring (nightly workflow + helper commands).

Typical use::

    cli/eval.py run --suite golden --json out.json
    cli/eval.py run --suite golden --json out.json --update-baseline
    cli/eval.py diff --last
    cli/eval.py report --json out.json --format markdown
    cli/eval.py ci --emit-github-workflow

Exit codes
----------
0  suite passed, no regression beyond threshold
1  harness/infrastructure error (bad config, unreadable suite, agent crash)
2  regression detected (structural diff or cost/latency delta > threshold)
3  no comparable baseline found (first run; use --update-baseline)

The module is dependency-light: PyYAML is used when available, otherwise a
small built-in loader/dumper covering the YAML subset used by
``eval/golden_tasks.yaml`` takes over so CI never breaks on a missing wheel.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional,