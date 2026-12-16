from __future__ import annotations

"""
success_distiller.py

Post-task 'Success Distiller' hook.

Runs after every task classified as SUCCESSFUL. Harvests the execution trace,
embeds the task signature, and either:

  * inserts a new candidate entry into knowledge_base/entries.jsonl, or
  * deduplicates against an existing entry (cosine similarity > 0.92) and
    increments that entry's `use_count` and `confidence` instead.

Entry schema:
    {
      "id":                  str,
      "task_type":           str,
      "signature_embedding": list[float],
      "strategy":            str,
      "tool_sequence":       list[str],
      "preconditions":       dict,
      "observed_metrics":    dict,
      "confidence":          float,
      "created_at":          str (ISO-8601 UTC),
      "source_task_id":      str
    }

(+ bookkeeping fields: `signature`, `use_count`, `last_seen_at`, `schema_version`)

Success-trace distiller
-----------------------

`distill_success_trace()` is the structured per-task distiller. It takes the
task spec, the ordered tool-call sequence, the wall-clock latency and the token
cost, and writes an entry of the form:

    {
      "id":             str,
      "task_signature": str,   # normalized task type + arg hash
      "winning_plan":   list[str],
      "preconditions":  dict,
      "duration_ms":    float,
      "token_cost":     float,
      "confidence":     float
    }

It fires on EVERY successful task, not only on failures. Entries are deduped by
`task_signature`, so repeated task types collapse into a single entry whose
`hit_count` is incremented and whose `duration_ms` / `token_cost` are averaged
across all observed runs.

`backfill_today()` seeds an empty KB from the day's task log (1098 tasks on a
typical day) by replaying each successful trace through the same distiller.

Wired into the task lifecycle as:

    on_task_complete(task, result)

It is NON-BLOCKING: the call returns immediately after enqueuing the harvest
job on a single background worker. Any failure inside harvesting is logged and
swallowed — harvesting can never fail the task that produced it.

Nightly batch distillation
--------------------------

In addition to the per-task hook, this module exposes `distill_successes()`, a
batch job that runs nightly (hour=2) over the day's successful task traces
(~602 traces on a typical day) and emits structured knowledge entries:

    {
      "intent":           str,
      "canonical_plan":   list[str],
      "tools":            list[str],
      "avg_latency_ms":   float,
      "avg_tokens":       float,
      "sample_trace_id":  str,
      "confidence":       float
    }

Per task the harvester extracts: intent cluster, tool/API sequence used, the
parameters that worked, latency, token cost, and whether the trace was
retry-free. Traces are clustered by intent similarity (embedding cosine >
0.85); within each cluster the shortest/cheapest trace is kept as the
canonical plan. At most 20 new entries are written per night, and clusters are
deduplicated against existing KB entries by intent hash.

Wired into the scheduler as:

    scheduler.add_job(distill_successes, 'cron', hour=2)

Nightly candidate distillation (task-type signatures)
-----------------------------------------------------

`distill_candidates()` is the second nightly job. It reads the day's task
traces (1344 traces on a typical day), groups them by task-type signature —
the ordered tool sequence plus a hash of the input schema — and, for every
cluster with >= 5 occurrences, emits a candidate knowledge entry:

    {
      "id":                    str (uuid4),
      "signature":             str,   # tool sequence + input schema hash
      "winning_tool_sequence": list[str],
      "avg_latency":           float,
      "token_cost":            float,
      "params":                dict,
      "sample_trace_id":       str,
      "occurrences":           int,
      "confidence":            float,
      "promoted":              false,
      "created_at":            str (ISO-8601 UTC)
    }

Candidates land in `knowledge/candidates.jsonl` and stay unpromoted until an
operator promotes them.

Wired into the scheduler as:

    scheduler.add_job(distill_candidates, 'cron', hour=3)

Exposed on the CLI as:

    kb distill --since 24h
    kb promote --id <uuid>

Post-task success-pattern hook
------------------------------

`on_task_completed()` runs on EVERY completed task (not only failures) and
writes a `success_pattern` knowledge entry to the KB:

    {
      "id":                str (uuid4),
      "kind":              "success_pattern",
      "intent_signature":  str,   # normalized prompt, IDs/paths/numbers masked
      "tool_sequence":     list[str],
      "params":            dict,
      "artifact":          str,   # final artifact path
      "created_at":        str (ISO-8601 UTC),
      "hits":              0,
      "confidence":        0.5
    }

The `intent_signature` is derived from the task prompt with UUIDs, hex ids,
filesystem paths and numbers masked, so semantically identical prompts collapse
onto one signature. The one-line 'what worked' summary is produced by a cheap
model call (`cheap_model_summarize`) and stored under `params["what_worked"]`.

The hook is invoked asynchronously after the success callback in
`src/agent/runner.py` and never blocks task completion, and it is capped at
ONE write per unique `intent_signature` per UTC day.
"""

import atexit
import hashlib
import json
import logging
import math
import os
import queue
import re
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("success_distiller")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_PATH = Path(os.environ.get("SUCCESS_DISTILLER_KB_PATH", "knowledge_base/entries.jsonl"))
EMBEDDING_DIM = int(os.environ.get("SUCCESS_DISTILLER_EMBED_DIM", "256"))
SIMILARITY_THRESHOLD = float(os.environ.get("SUCCESS_DISTILLER_SIM_THRESHOLD", "0.92"))
BASE_CONFIDENCE = float(os.environ.get("SUCCESS_DISTILLER_BASE_CONFIDENCE", "0.55")

# --------------------------------------------------------------------------- #
# Post-task success-pattern hook
# --------------------------------------------------------------------------- #

SUCCESS_PATTERN_KIND = "success_pattern"
SUCCESS_PATTERN_CONFIDENCE = 0.5
SUCCESS_PATTERN_MAX_WRITES_PER_SIGNATURE_PER_DAY = 1

# Masking rules applied to the raw prompt before hashing it into an intent
# signature. Order matters: UUIDs/hex ids before bare numbers, absolute paths
# before relative ones.
_INTENT_MASK_RULES: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-f