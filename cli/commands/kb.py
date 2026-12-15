"""`kb` -- knowledge-base command group for the agent CLI.

Storage is a single JSON document (default: ``$KB_STORE`` or
``~/.local/share/agent-kb/entries.json``) so the knowledge base is portable,
inspectable and cheap to back up.

The module is intentionally usable in two ways:

1. As a CLI command group with four verbs::

       kb search "how do I refactor a module" --task-type refactor --limit 5
       kb add --signature "refactor/extract-helper" --params '{"inline":true}' \
             --note "extract helper before touching {target}" --tags refactor,safety
       kb prune --stale-days 30
       kb stats
       kb export --format md --out KB.md

   * ``kb search`` ranks entries by signature/embedding similarity and prints
     confidence and sample_count alongside the score.
   * ``kb add`` writes a manual entry with ``confidence=1.0`` and ``source=manual``.
   * ``kb prune`` archives entries with no hits for ``--stale-days`` days into
     ``knowledge/archive.jsonl`` (next to the store) and drops them from the store.
   * ``kb stats`` prints the entry count, the top-10 most-retrieved signatures,
     the hit-rate (``tasks_that_retrieved_a_hit / total_tasks``) and the average
     confidence.

2. As a library, so the planner can pull context before generating a plan::

       from agent_cli.kb import kb_search

       for hit in kb_search("migrate the database schema", task_type="migration", limit=3):
           print(hit.pattern, hit.score)

       context = kb_search("migrate the database schema").as_prompt_context()

The task planner is wired to ``kb search``: ``planner_prompt()`` prepends the
retrieved entry's ``winning_params`` to the prompt as a *proven configuration*
block, and records the task so the hit-rate in ``kb stats`` stays meaningful.

Register the group from the main entrypoint::

    from agent_cli.kb import register_kb
    register_kb(subparsers)          # argparse subparsers / click-like group
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
