"""kb analyze — mine failed tasks for recurring failure modes.

`kb analyze` clusters failed tasks (and, once the tiered rubric is in place,
tasks that executed but did not resolve) into failure modes using embedding
clustering, then emits a ranked report:

  * the top N clusters by frequency (default 10)
  * 3 representative task IDs per cluster (medoid-biased)
  * the failing tool and the prompt span implicated in the failure
  * a draft ``rule_update`` entry per cluster

Modes:

  kb analyze                       human-readable ranked report on stdout
  kb analyze --propose             write candidate rules to proposed_rules.yaml
                                   for human review (never auto-applied)
  kb analyze --since 7d --json     machine-readable payload for the dashboard

Examples:
    kb analyze --since 7d
    kb analyze --since 30d --top 10 --json > analysis.json
    kb analyze --propose --min-cluster-size 3
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # optional; a minimal emitter is used when unavailable
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None


# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

DEFAULT_TOP_K = 10
DEFAULT_REPRESENTATIVES = 3
DEFAULT_MIN_CLUSTER_SIZE = 2
DEFAULT_DISTANCE_THRESHOLD = 0.35  # cosine distance
DEFAULT_EMBEDDING_DIM = 384
PROPOSED_RULES_PATH = Path("proposed_rules.yaml")
RULE_KIND = "rule_update"
RULE_STATUS_PROPOSED = "proposed"
MAX_PROMPT_SPAN_CHARS = 160


# --------------------------------------------------------------------------- #
# Failure records
# --------------------------------------------------------------------------- #

TIER_HARD = "hard_failure"        # executed=0 / task never completed
TIER_QUALITY = "quality_failure"  # executed=1 and resolved=0 (tiered rubric)


@dataclass