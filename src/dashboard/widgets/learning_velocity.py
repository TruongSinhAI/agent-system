"""Learning velocity widget for the ops dashboard.

Panels
------
1. KB growth sparkline ....... entries added / deduplicated / pruned per day
2. Retrieval hit rate ........ trailing 7- and 30-day hit rate with the
                               ``kb_delta_ms`` latency impact overlaid
3. Quality histogram ......... graded rubric score distribution with a
                               rolling 30-day mean trend line
4. Knowledge gaps ............ top-10 most-reused entries and top-5 task types
                               with zero retrieval coverage
5. Learning velocity ......... 30-day sparkline of traces recorded, rules
                               generated and rules cited in real task runs,
                               plus the KB coverage line

Cite tracking
-------------
The executor logs, for every task execution, the ``rule_ids`` it injected into
the prompt. Series (c) of the sparkline is therefore the set of rules that were
actually cited, which makes generated-but-never-cited rules visible as a gap
between series (b) and series (c).

Scriptable / alertable surface
------------------------------
    ops-dashboard --widget learning_velocity --json
    ops-dashboard --widget learning_velocity --register-alerts

Threshold alert registered by this widget:

    kb_hit_rate < 0.20   (armed only once the trailing window holds >= 1000 tasks)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# thresholds
# --------------------------------------------------------------------------- #

KB_HIT_RATE_MIN = 0.20
KB_HIT_RATE_MIN_TASKS = 1000
ALERT_RULE_ID = "kb_hit_rate_low"
ALERT_METRIC = "kb_hit_rate"
ALERT_OPERATOR = "<"
ALERT_VALUE = KB_HIT_RATE_MIN
ALERT_SEVERITY = "warning"
ALERT_OWNER = "ops-knowledge"

TRAILING_WINDOWS = (7, 30)
QUALITY_BINS = 10
ROLLING_MEAN_WINDOW = 30
TOP_REUSED = 10
TOP_GAPS = 5

SPARK_RAMP = "\u2581\u2582\u2583\u