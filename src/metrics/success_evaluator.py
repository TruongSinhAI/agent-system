"""Hardened task-success predicate.

Replaces the previous vacuous binary success flag with an explicit four-state
outcome and a non-negotiable evidence requirement.

Why
---
A trailing 7-day window reported 100.0% success / 0 failures over ~557 tasks/day
(~3,900 runs). For a workload of that size a zero-failure week is statistically
implausible; the likelier explanation is a vacuous or always-true success check
(e.g. ``bool(returncode == 0)`` where ``returncode`` was never populated, or a
predicate that short-circuits to ``True`` when its evidence is missing).

What changed
------------
1. ``TaskOutcome`` is a four-state enum: SUCCESS, SUCCESS_DEGRADED, NOOP, FAILURE.
2. SUCCESS requires **>= MIN_INDEPENDENT_ASSERTIONS (2)** *independent* assertions
   to pass, and at least one of them must be an *output postcondition*
   (non-empty result, schema validation, or expected artifact existence).
   A clean exit/return status alone is never sufficient.
3. Missing, unobservable, or unevaluated evidence can never manufacture a pass;
   it demotes the result to SUCCESS_DEGRADED (or FAILURE when a required
   postcondition is violated).
4. Every result is stamped with ``success_definition_version`` so historical
   metrics can be re-scored after the definition changes and so dashboards can
   never silently mix incompatible definitions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Definition versioning
# --------------------------------------------------------------------------- #

#: Bump this whenever the semantics below change. Results are only comparable
#: within a single version; cross-version aggregation must go through
#: ``rescore_historical`` so that old rows are re-mapped explicitly.
SUCCESS_DEFINITION_VERSION = "2.0.0"

#: Version used by the old always-true boolean predicate.
LEGACY_BINARY_VERSION = "1.0.0-binary"

#: Minimum number of *independent* assertions that must pass for SUCCESS.
MIN_INDEPENDENT_ASSERTIONS = 2

#: Outcomes that count as "the task did what it