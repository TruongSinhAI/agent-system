"""Automated knowledge-capture pipeline.

This module implements the *self-improvement* half of the agent stack:

1. **Capture** -- a ``TaskCompleted`` hook runs after every task.  The task's
   execution trace is embedded and normalised; if the resulting vector is
   *novel* (cosine similarity ``< 0.85`` against every entry already present in
   the knowledge base) a distilled entry is written, append-only, to
   ``data/kb/entries.jsonl``::

       # src/hooks/post_task.py
       from src.knowledge.compactor import TaskCompleted
       TaskCompleted().on_task_completed(task_payload)

2. **Distil** -- novelty is only half the job.  The entry body is produced by a
   *cheap* model using a fixed prompt::

       Extract the reusable pattern from this task execution in <=120 words,
       as: WHEN <trigger> / DO <steps> / AVOID <pitfalls>

   The model call is pluggable (``KB_DISTILLER=my.module.my_distill_fn``) and a
   deterministic, stdlib-only heuristic distiller is used when no model is
   configured, so the pipeline is runnable in tests and offline.

3. **Index** -- every append is mirrored into a SQLite **FTS5** index
   (``data/kb/entries.sqlite3``) so retrieval is a single
   ``SELECT ... FROM entries_fts WHERE entries_fts MATCH ?`` away.  The index is
   rebuilt lazily whenever the JSONL file is newer than the database.

4. **CLI** -- exposed through the ``kb`` command group::

       kb capture --task <id>        # manual capture for one recorded task
       kb capture --dry-run          # preview the prompt + distilled entry
       kb search "reset the staging db"
       kb nightly                    # alias used by cron / scheduler

Entry schema (one JSON object per line in ``entries.jsonl``)::

    {
      "id": "kb_1f0a...",
      "task_type": "db_migration",
      "trigger_signature": "user asked to migrate postgres schema",
      "approach": "...",
      "steps": ["...", "..."],
      "tools_used": ["bash", "edit_file"],
      "outcome": "success",
     