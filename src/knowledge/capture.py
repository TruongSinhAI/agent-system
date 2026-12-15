Automated knowledge-capture pipeline.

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

5. **Auto-capture** -- in addition to the manual ``kb capture`` path, a hook is
   registered to fire after *every successful* task.  The record is serialised
   into a ``KnowledgeEntry`` and appended to ``knowledge/entries.jsonl``
   together with its embedding vector::

       {
         "task_type": "<str>",
         "normalized_prompt": "<str>",       # lowercased, whitespace-collapsed
         "tool_call_sequence": ["bash", "edit_file", "bash"],
         "final_output_hash": "sha256:...",  # first 16 hex chars of the output
         "latency_ms": 4821,
         "token_cost": 12743,
         "embedding": [0.013, -0.204, ...]   # float32, L2-normalised
       }

   The serialiser is total: missing fields fall back to ``""`` / ``[]`` / ``0``
   so a malformed task record can never abort the hook, and the append is
   performed under a per-file lock so concurrent tasks cannot interleave a
   partial line.

   **Dedupe.**  Before appending, the new vector is compared against every
   existing entry.  When the cosine similarity exceeds ``0.92`` the entry is
   *merged* rather than appended: the surviving entry keeps its ``id`` and
   ``embedding`` (re-averaged with the new vector), while ``tool_call_sequence``,
   ``latency_ms`` and ``token_cost`` are aggregated and ``occurrences`` is
   incremented.  Similarities in ``[0.85, 0.92]`` append a distinct entry, and
   anything below ``0.85`` is treated as novel by step 1.

   **Config.**  Auto-capture is gated by a ``capture_enabled`` flag read from
   config (``kb.capture_enabled``, default ``true``); when it is false the hook
   returns immediately without touching the JSONL file or the FTS5 index.

   **API.**  Both paths are exposed on the store::

       kb = KnowledgeBase(path="knowledge/entries.jsonl")
       kb.capture(task_record)          # -> KnowledgeEntry (appended or merged)
       kb.query(text, k=5)              # -> [KnowledgeEntry, ...]

   ``capture`` performs serialisation, embedding, dedupe and index mirroring in
   one call and returns the entry that was written or merged; ``query`` embeds
   ``text`` and returns the ``k`` nearest entries by cosine similarity, falling
   back to the FTS5 index when no embeddings are available.