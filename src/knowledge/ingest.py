```python
#!/usr/bin/env python3
"""Knowledge-base writer + backfill for the agent runtime.

Four responsibilities live in this module:

1. **Runtime writer** -- ``KnowledgeBase.ingest(outcome)`` is called from the
   task runner's ``finally`` block after every task.  It serializes a single
   structured entry::

       {
         task_type, input_signature, plan, steps, tool_calls,
         output_hash, rubric_score, latency, cost, tags
       }

   Entries are *deduplicated* by a normalized signature built from
   ``sorted(tool-call sequence) + task_type + input hash``.  Repeated task
   types therefore collapse onto one row that accumulates counters
   (``seen_count``, ``avg_score``, ``avg_latency``, ``total_cost``, ...)
   instead of producing hundreds of near-identical rows.

2. **Post-task knowledge extraction** -- ``KnowledgeIngester.ingest(task_record)``
   is the automatic teardown hook.  After every completed task it writes one
   JSON entry per task to ``knowledge/entries/*.json`` using the canonical
   schema::

       {
         id, task_type, timestamp, intent_summary, inputs_hash,
         steps_taken[], tools_used[], artifacts_written[],
         duration_ms, tokens_used, verification_result, reusable,
         seen_count, confidence
       }

   ``intent_summary`` is an LLM-compressed 1-2 sentence restatement of the
   task (with a deterministic heuristic fallback when no model is wired in).
   Entries are deduplicated on ``(task_type, inputs_hash)``: a repeat of the
   same work increments ``seen_count`` on the existing file instead of
   creating a duplicate, and entries seen more than three times are marked
   ``confidence: "high"``.  ``KnowledgeIngester.ingest_batch()`` runs the same
   logic over historical task logs for backfill.

3. **Backfill** -- ``python scripts/backfill_kb.py --days 30`` (or
   ``python scripts/backfill_knowledge.py --days 30``) seeds the same store
   from existing task logs, and additionally clusters historical traces by
   ``task_class`` to synthesize ~10-20 canonical playbook entries

4. **Automatic JSONL knowledge capture** -- every completed task appends one
   JSONL record to ``knowledge/base.jsonl`` (append-only, one object per line,
   created on first write) using the schema::

       {
         id, ts, task_type, prompt_hash, plan_steps[], tools_used[],
         duration_ms, tokens, retries, outcome, artifacts[],
         extracted_facts[]
       }

   ``extract_facts()`` runs after the task finishes and issues a single cheap
   LLM call that returns 1-3 reusable heuristics phrased as
   ``"when task_type==X, do Y because Z"``.  Each extracted fact is tagged with
   the task's embedding vector so it can be retrieved later by semantic
   similarity rather than by exact ``task_type`` match.  Failures in the
   heuristic extraction are non-fatal: the record is still written with an
   empty ``extracted_facts[]`` and ``outcome`` reflecting the real task result.

   ``python scripts/backfill_knowledge_base.py --days 30`` replays the existing
   task log for the last 30 days through the same writer so the currently-empty
   knowledge base is not empty tomorrow.
"""
```