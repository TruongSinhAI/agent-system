8. **KnowledgeCaptureAgent** -- a third hook, registered on the task runner,
   fires after *every* completed task, successful or not, so the store also
   learns from what did not work.  It is invoked from the task executor's
   ``finally`` block, which is the only place that runs on both the success and
   the failure path, so a crashed or cancelled task is captured exactly once.
   It is deliberately independent of the two paths above: it never reads their
   files and never blocks their writes::

       # src/knowledge/agent.py
       class KnowledgeCaptureAgent:
           def on_task_completed(self, task) -> CaptureRecord: ...

   **Record.**  The agent extracts one structured record per task::

       {
         "task_signature": "<normalised verb + object + tool-sequence hash>",
         "outcome": "success | failure | cancelled",
         "steps_taken": 7,
         "tools_used": ["bash", "edit_file"],
         "duration_ms": 4821,
         "tokens_used": 12743,
         "error_or_retry_notes": "<last error text, retry count, or null>",
         "reusable_snippet": "<WHEN / DO / AVOID, <=120 words>"
       }

   ``task_signature`` is the normalised task type concatenated with a hash of
   the tool sequence, so two tasks that differ only in the order in which they
   invoked tools are not folded together.

   It is appended to the same ``knowledge/entries.jsonl`` as the fuzzy path,
   under a separate ``kind: "agent_capture"`` discriminator so the two readers
   can filter without parsing each other's fields.

   **Dedupe.**  ``task_signature`` is embedded and compared against the
   signatures already in the store.  When the cosine similarity exceeds
   ``0.85`` the record is *merged* into the existing row: no duplicate line is
   written, ``hits`` is incremented by one (the counter, not a new row, is what
   repeated identical tasks append), ``last_used_at`` is refreshed and
   ``successful_strategy`` / ``reusable_snippet`` are overwritten only when the
   incoming task succeeded (a failed task must not clobber a proven recipe).
   Similarities at or below ``0.85`` append a new row with ``hits = 1``.

   **Backfill.**  The store ships empty, so the first run seeds it: the agent
   replays the last 7 days of execution logs through the same ``on_task_completed``
   path, reusing the dedupe rule above so replayed duplicates collapse into the
   counters rather than into repeated rows.  The replay is idempotent and
   bounded by a marker file recording the newest log offset already ingested.

   **CLI.**  Exposed on the existing ``kb`` group::

       kb capture --last      # capture the most recently completed task
       kb backfill --days 7   # seed the store from the last 7 days of logs
       kb stats               # rows, hits distribution, top reused signatures

   ``kb capture --last`` reads the tail of the task log rather than a task id,
   so it works from cron without plumbing; ``kb backfill`` is the same code path
   over a date range; ``kb stats`` prints the row count, the ``hits``
   distribution (1, 2, 3-9, 10+) and the top signatures by hits.