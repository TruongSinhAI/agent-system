"""Prompt assembly with retrieval-augmented prior experience.

Adds a `retrieve_context(task)` step that runs *before* prompt assembly:

  1. embed the task statement,
  2. query the knowledge base for the top-k (default 3) entries whose
     signature similarity exceeds the floor (default 0.70),
  3. inject the survivors under a clearly delimited
     `<retrieved_prior_experience>` block that instructs the model to apply
     them only when relevant,
  4. log the retrieved entry IDs into the task trace so retrieval quality is
     measurable downstream.

Prior-experience injection happens *before planning*: the caller runs
`knowledge.search(task_description, k=3)` and the resulting heuristics are
appended to the system prompt inside a fenced
`### Prior successful approaches` block, each hit carrying its entry id,
approach, tools and parameters. The prompt also requires a post-task
`knowledge_feedback` field (`none | confirmed | contradicted` plus the
consulted entry ids) so the ingest pipeline can score and retire weak entries.

After the task completes, `record_outcome()` updates the rolling
`usefulness_score` of every consulted entry: +1 when the task succeeded fast
(no retries, no manual correction), -1 when it required retries or manual
correction. Entries whose rolling score drops below 0 are pruned by `prune()`
and removed from `knowledge/entries/` on the next flush.

The whole feature is gated behind the `KB_INJECTION_ENABLED` environment flag
and bounded by a max injected-token budget (default 800). When the flag is off,
the knowledge base is empty/unreachable, or every candidate falls below the
similarity floor, the step degrades gracefully to a zero-context result: the
prompt is assembled exactly as it would have been without retrieval.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_INJECTION_ENABLED_ENV = "KB_INJECTION_ENABLED"
KB_TOP_K_ENV = "KB_TOP_K"