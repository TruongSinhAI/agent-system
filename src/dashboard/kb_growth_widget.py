"""Ops dashboard: knowledge-base growth widget and `kb` CLI.

Adds `KBGrowthWidget`, which renders three panels:

  (a) KB entry count sparkline over the trailing 30 days,
  (b) top-10 most-reused task recipes by `reuse_count`,
  (c) a "coverage gap" list of task_types with more than 20 daily
      occurrences and zero KB entries.

Adds `KnowledgeCompoundWidget`, rendered by `dashboard --widget kb`, which
renders four panels:

  (a) KB entry count with a 30-day zero-based sparkline,
  (b) playbook hit rate -- % of today's tasks that matched an existing
      playbook,
  (c) median tokens/latency for playbook-matched vs cold-start tasks,
      side by side,
  (d) top 5 signatures by volume with their promotion status.

The same four panels are exportable as CSV with `dashboard --widget kb
--csv`. The coverage-gap list is exposed as CSV by the CLI command
`kb gaps --min-occurrences 20`.

Adds `KBGrowthCoverageWidget`, rendered by `dashboard --widget kb_growth`,
which renders four panels:

  (a) KB entry count with a 30-day zero-based sparkline,
  (b) entries-added vs. entries-retrieved ratio per day,
  (c) top-5 most-retrieved signatures,
  (d) a "cold spot" list of the 10 highest-frequency task types with zero
      matching KB entries.

The same four panels are exportable as CSV with `dashboard --widget
kb_growth --csv`. Retrieval-hit-rate per task type is printed by the CLI
command `kb coverage --by task_type`.
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import Iterable, List, Optional, Protocol, Sequence, Tuple

SPARKLINE_BLOCKS = " .:-=+*#%@"
SPARKLINE_DAYS = 30
TOP_RECIPE_LIMIT = 10
TOP_SIGNATURE_LIMIT = 5
COLD_SPOT_LIMIT = 10
DEFAULT_MIN_OCCURRENCES = 20
WIDGET_KB = "kb"
WIDGET