```python
"""Prompt assembly with retrieval-augmented prior experience.

Adds a `retrieve_context(task)` step that runs *before* prompt assembly:

  1. embed the task statement,
  2. query the knowledge base for the top-k (default 5) entries whose
     similarity exceeds the floor (default 0.70),
  3. inject the survivors under a clearly delimited
     `<retrieved_prior_experience>` block that instructs the model to apply
     them only when relevant,
  4. log the retrieved entry IDs into the task trace so retrieval quality is
     measurable downstream.

Prior-experience injection happens *before planning*: the caller runs
`knowledge.search(task_description, k=5)` and the resulting heuristics are
appended to the system prompt inside a fenced
`### Prior experience with similar tasks` block, each hit carrying its entry id
and age. The prompt also requires a post-task `knowledge_feedback` field
(`none | confirmed | contradicted` plus the consulted entry ids) so the ingest
pipeline can score and retire weak entries.

The whole feature is gated behind the `KB_INJECTION_ENABLED` environment flag
and bounded by a max injected-token budget (default 800). When the flag is off,
the knowledge base is empty/unreachable, or every candidate falls below the
similarity floor, the step degrades gracefully to a zero-context result: the
prompt is assembled exactly as it would have been without retrieval.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, List, Mapping, Protocol, Sequence

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_INJECTION_ENABLED_ENV = "KB_INJECTION_ENABLED"
KB_TOP_K_ENV = "KB_TOP_K"
KB_MIN_SIMILARITY_ENV = "KB_MIN_SIMILARITY"
KB_MAX_INJECTED_TOKENS_ENV = "KB_MAX_INJECTED_TOKENS"

# The prior-experience search runs with k=5 so the planner sees a wider net
# than the generic top-k retrieval path.
DEFAULT_TOP_K = 5
PRIOR_EXPERIENCE_TOP_K = 5
DEFAULT_MIN_SIMILARITY = 0.