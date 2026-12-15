```python
"""src/core/knowledge/distiller.py

Post-task knowledge distillation.

Runs after every *successful* task.  It extracts the reusable shape of the work
that was just performed --

    (task_signature, inputs, resolved steps, tools/APIs used,
     artifacts produced, elapsed time)

-- and writes a structured entry into the knowledge base using the contract:

    {
      "id":             str,
      "signature_hash": str,
      "domain":         str,
      "procedure":      [str, ...],
      "tool_calls":     [str, ...],
      "outcome":        str,
      "tokens_used":    int,
      "created_at":     str,   # ISO-8601, UTC
      "hit_count":      int
    }

A `should_distill()` guard keeps the base small and meaningful:

  * trivial tasks (<= TRIVIAL_MAX_STEPS resolved steps, no tools, no
    artifacts, sub-second) are skipped;
  * a signature already present in the base is skipped unless the pattern has
    actually recurred (occurrences >= REPEAT_THRESHOLD), in which case the
    existing entry is merged and its `hit_count` bumped;
  * novel signatures are always stored.

Lifecycle wiring (src/core/runner.py)::

    from src.core.knowledge.distiller import on_task_complete

    class Runner:
        ...
        def on_task_complete(self, task, result):
            if not result.success:
                return                      # only successful tasks are distilled
            on_task_complete(
                task=task,
                result=result,
                store=self.knowledge_base,
                distiller=self.distiller,
                elapsed_s=result.elapsed_s,
            )

Distillation is best-effort: any internal failure is logged and swallowed so it
can never break the task pipeline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "KnowledgeEntry",
    "TaskDistillation