```python
"""Automatic post-task capture for the knowledge base.

Every completed task is funnelled through :func:`on_task_complete`, which
normalises the task payload and appends **exactly one** capture record to
``data/knowledge/entries.jsonl``.  No manual curation is required: the
knowledge base grows from zero entries purely as a side effect of the task
lifecycle.

Record schema
-------------
``task_id``, ``timestamp``, ``task_type``, ``prompt_signature``,
``tools_invoked``, ``token_cost``, ``duration_ms``, ``verification_result``,
``extracted_pattern``.

The JSONL file is the append-only source of truth.  A SQLite index
(``data/knowledge/index.sqlite``) with an FTS5 table over ``task_type`` and
``extracted_pattern`` is rebuilt nightly (and on demand via
:py:meth:`Collector.rebuild_index`) so that lookups are cheap.

Wiring
------
Register the hook once, at executor construction time::

    from src.core.executor import Executor
    from src.core.knowledge import install

    install(Executor)          # or install(executor_instance)

``install`` attaches :func:`on_task_complete` to the executor's completion
callbacks (``on_task_complete`` / ``on_complete`` / ``_fire_complete``) and
to the ``TaskResult`` post-processing path, so every finished task lands in
the knowledge base without further plumbing.

Public API
----------
``Collector.record(task)``            -> append one capture record
``Collector.top(task_type, k=3)``     -> most recent / cheapest entries
``Collector.search(query, k=20)``     -> FTS5 lookup over the nightly index
``Collector.rebuild_index()``         -> rebuild ``index.sqlite``
``on_task_complete(task)``            -> lifecycle hook (thin wrapper)
``install(target)``                   -> wire the hook into an executor
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR