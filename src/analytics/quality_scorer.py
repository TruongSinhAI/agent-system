```python
#!/usr/bin/env python3
"""Task runner with multi-dimensional quality scoring.

Replaces the binary success/fail metric with a `QualityReport` composed of four
sub-scores, each normalized to a 0-100 scale:

  1. efficiency        1 - (tokens_used / median_tokens_for_task_class)
  2. step_economy      1 - ((retries + redundant_tool_calls) / total_steps)
  3. completeness      rubric checklist derived from the task type
  4. self_consistency  agreement between the verifier verdict and verdicts
                       produced by re-running it against temperature-shifted
                       prompts

Reports are persisted to `data/quality_scores.parquet` and surfaced as a
`quality` field alongside the legacy `success` field in the daily report.

CLI:
    task_runner.py run --task-id ... --score-quality
    task_runner.py report [--date 2024-01-01]
    task_runner.py medians
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

DATA_DIR = Path(os.environ.get("TASK_RUNNER_DATA_DIR", "data"))
QUALITY_SCORES_PATH = DATA_DIR / "quality_scores.parquet"
REPORTS_DIR = DATA_DIR / "reports"

# --------------------------------------------------------------------------- #
# Task classes / medians
# --------------------------------------------------------------------------- #

TASK_CLASS_UNKNOWN = "general"

# Fallback medians (tokens) used when the persisted history does not yet hold
# enough samples for a task class. Overridden at runtime by observed history.
DEFAULT_MEDIAN_TOKENS: Dict[str, float] = {
    "general": 4000.0,
    "code_generation": 9000.0,
    "refactor": 7000.0,
    "research": 12000.0,
    "data_analysis": 10000.0,