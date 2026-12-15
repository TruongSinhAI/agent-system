"""Post-task knowledge extraction hook.

Runs after every *successful* task, parses the execution trace, distills a
reusable "learning" record with a cheap local LLM pass, deduplicates it
against the existing knowledge base by semantic similarity, and persists it to
``data/kb.sqlite`` behind an FTS5 index.

Public surface
--------------
``extract_and_store(task_record)``   -- the hook itself (idempotent, never raises)
``KnowledgeExtractor``               -- injectable/ configurable implementation
``install_auto_extract(runner, cfg)``-- wires the hook into a task runner
``search(query, k)``                 -- FTS5 retrieval helper

Config
------
    knowledge:
      auto_extract: true          # master switch
      db_path: data/kb.sqlite
      similarity_threshold: 0.88
      embedding:
        provider: local           # local | http
        base_url: http://127.0.0.1:11434/v1
        model: nomic-embed-text
        dim: 384
      llm:
        base_url: http://127.0.0.1:11434/v1
        model: llama3.2:3b
        max_tokens: 400
        temperature: 0.1
      max_tags: 8
      min_confidence: 0.0         # below this, drop the learning
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

log = logging.getLogger("knowledge")

__all__ = [
    "extract_and_store",
    "KnowledgeExtractor",
    "KnowledgeStore",
    "install_auto_extract",
    "search",
    "LearningRecord",
    "TraceSummary",
]

DEFAULT_DB_PATH = "data/kb.sqlite"
DEFAULT_SIMILARITY_THRESHOLD = 0.88
DEFAULT_EMBED_DIM = 384
SC