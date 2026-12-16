8. **KnowledgeCaptureAgent** -- a third hook, registered on the task runner,
   fires after *every* completed task, successful or not, so the store also
   learns from what did not work.  It is deliberately independent of the two
   paths above: it never reads their files and never blocks their writes::

       # src/knowledge/agent.py
       class KnowledgeCaptureAgent:
           def on_task_completed(self, task) -> CaptureRecord: ...

   **Record.**  The agent extracts one structured record per task::

       {
         "task_signature": "<normalised verb + object>",
         "intent": "<one-line restatement of the user's request>",
         "tools_used": ["bash", "edit_file"],
         "successful_strategy": "<what actually closed the task>",
         "duration_ms": 4821,
         "token_cost": 12743,
         "reusable_pattern": "<WHEN / DO / AVOID, <=120 words>"
       }

   It is appended to the same ``knowledge/entries.jsonl`` as the fuzzy path,
   under a separate ``kind: "agent_capture"`` discriminator so the two readers
   can filter without parsing each other's fields.

   **Dedupe.**  ``task_signature`` is embedded and compared against the
   signatures already in the store.  When the cosine similarity exceeds
   ``0.85`` the record is *merged* into the existing row: no duplicate line is
   written, ``hits`` is incremented by one, ``last_used_at`` is refreshed and
   ``successful_strategy`` / ``reusable_pattern`` are overwritten only when the
   incoming task succeeded (a failed task must not clobber a proven recipe).
   Similarities at or below ``0.85`` append a new row with ``hits = 1``.

   **CLI.**  Exposed on the existing ``kb`` group::

       kb capture --last      # capture the most recently completed task
       kb stats               # rows, hits distribution, top reused signatures

   ``kb capture --last`` reads the tail of the task log rather than a task id,
   so it works from cron without plumbing; ``kb stats`` prints the row count,
   the ``hits`` distribution (1, 2, 3-9, 10+) and the top signatures by hits.