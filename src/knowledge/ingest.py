#!/usr/bin/env python3
"""Knowledge-base writer + backfill for the agent runtime.

Nine responsibilities live in this module:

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
   ``"when task_type==X, do Y because Z

5. **Automatic post-task knowledge extractor** -- after every *successful*
   task the executor serializes a playbook record::

       {
         task_type, prompt_hash, tool_sequence[], args_pattern,
         duration_ms, token_count, resolution_steps[]
       }

   and upserts it into the KB as a ``kind: "playbook"`` entry keyed by
   ``task_type + normalized intent``.  ``normalized_intent`` is the lowercased,
   punctuation-stripped, stop-word-trimmed form of the task's intent string.
   Before writing, the intent string is embedded and compared against the
   existing playbook rows for that ``task_type``: when cosine similarity
   exceeds **0.92** the record is *not* inserted as a new row -- instead the
   matching row's ``occurrences`` counter is incremented (and its
   ``last_seen``/``avg_duration_ms``/``avg_token_count`` aggregates updated),
   so recurring work collapses onto a single canonical playbook entry rather
   than accumulating near-duplicates.  Only genuinely novel intents (similarity
   <= 0.92) create a new row with ``occurrences: 1``.

   The extractor is wired into the task executor's completion hook and runs
   **async / non-blocking**: it is dispatched as a background task with a
   **200 ms timeout**, so it never delays the caller's return.  Any exception
   or timeout is caught and logged at WARNING level (``kb.extractor.error``)
   and is **never fatal** to the task -- a failed knowledge write leaves the
   task outcome untouched.

   The store is seeded by a backfill job over the last **7 days** of task
   logs (``python scripts/backfill_playbooks.py --days 7``), which replays the
   same serialization + cosine-similarity upsert path so historical traces
   populate ``occurrences`` counts consistently with live captures.

6. **Novel-signal post-task ingestion hook** -- ``ingest_on_novelty(task_record)``
   writes exactly one knowledge entry per completed task, but only when the
   task carries a *novel* signal.  The entry uses the schema::

       {
         id, task_id, timestamp, task_type, prompt_hash, tools_used[],
         latency_ms, token_cost, outcome, extracted_rule
       }

   Ingestion is triggered when **any** of the following holds:

   * **(a)** ``task_type`` has not been seen in the last **50** entries;
   * **(b)** ``latency_ms`` exceeds **2x** the rolling **p95** latency for that
     ``task_type``;
   * **(c)** ``token_cost`` exceeds **3x** the rolling **median** token cost for
     that ``task_type``;
   * **(d)** the task required more than **2** tool retries.

   ``extracted_rule`` is the single distilled heuristic produced for the task
   (LLM-compressed when a model is wired in, otherwise a deterministic
   ``"when task_type==X and <trigger>, do Y"`` fallback built from the trigger
   that fired).  Entries are **deduplicated on ``prompt_hash``**: a repeat of an
   identical task updates nothing and never bloats the store.

   The hook is registered as a callback in the task executor's ``finally``
   block, so it runs after every task regardless of success or failure and
   **never blocks or fails the task** -- exceptions are swallowed and logged at
   WARNING level (``kb.novelty.ingest.error``).

7. **Automatic post-task writer + nightly compaction** -- ``kb_writer.record(task)``
   is registered as a post-task hook and runs on **every** task completion.
   It extracts a five-field projection of the finished task

8. **Nightly success-trace ingestion pipeline** -- ``ingest_success_traces()``
   runs as a nightly job (``python scripts/ingest_success_traces.py``) over the
   day's task log -- **882 entries** in the current run.  The job

   * reads the day's log and **groups

9. **Automatic post-task capture pipeline (SQLite + FTS5)** -- after every task
   completes, the runner serializes a compact capture record::

       {
         task_type, normalized_input_signature, tool_calls_made,
         prompt_variant_used, latency_ms, token_cost, output_hash, success
       }

   and upserts it into a SQLite-backed store at ``data/kb.sqlite``.  The store
   carries an **FTS5 index over ``task_type + input_signature``** so retrieval
   is a full-text match rather than a table scan.

   Rows are **deduplicated by ``normalized_input_signature``**: 999 similar
   tasks collapse into a single entry whose ``seen_count`` is incremented and
   whose ``avg_latency_ms`` is maintained as a running mean, instead of
   producing 999 near-identical rows.

   Two entry points are exposed:

   * ``KnowledgeBase.record(task_result)`` -- called from the task runner's
     ``finally`` block after every task (success or failure); it performs the
     serialize + ded

10. **Automatic post-task ingestion pipeline** -- after every completed task,
    the runner serializes a trace record::

        {
          task_type, normalized_input_signature, tool_call_sequence,
          final_output_hash, duration_ms, token_count, retry_count
        }

    together with an **embedding of the task description**, and writes it into
    the knowledge base.  Deduplication is performed on a **fuzzy hash of the
    input signature** at a similarity **threshold of 0.92**: when the incoming
    signature matches an existing entry above that threshold the record is
    *not* appended -- instead the existing entry's ``seen_count`` is
    incremented and its ``avg_duration_ms`` / ``avg_tokens`` aggregates are
    updated in place, so near-duplicate

11. **Automatic post-task auto-ingest pipeline (JSONL + TF-IDF retrieval)** --
    after every *successful