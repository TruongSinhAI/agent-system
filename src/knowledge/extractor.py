Knowledge-base ingestion pipeline (``learning.ingest``)
-------------------------------------------------------

The hook above only records *what happened*; this section builds the
ingestion path that turns those records into retrievable knowledge.
``KnowledgeExtractor`` is the single end-of-task entry point: it runs the
three extractors below against the finished task record, normalizes every
result into a ``KnowledgeEntry``, and appends it to
``data/knowledge_base/entries.jsonl`` (the same JSONL store the recall path
reads and the FTS5 index is built from).

  ResolutionExtractor -- fires when a task needed **more than one attempt** or
  **exceeded its baseline latency**.  The first attempt and the final attempt
  are diffed (prompt normalization, tool-call deltas, error messages, retry
  notes) and a ``resolution`` entry is emitted mapping the observed
  ``failure_pattern`` onto the procedure that actually closed it out.  Tasks
  that succeeded on the first attempt inside baseline latency emit nothing.

  ProcedureExtractor -- fires when a task's **prompt hash recurs >= 3 times**
  in the store's history.  The recurring prompts are clustered (hash bucket
  first, then embedding clustering inside the bucket) and a single canonical
  ``procedure`` entry is emitted for the cluster: the canonical prompt, the
  merged tool-call sequence, and the argument schema shared by the cluster
  members.  Sub-threshold clusters (1-2 occurrences) are not emitted.

  CorrectionExtractor -- fires when a **human edit, a revert, or negative
  feedback** touches a task's output.  The original prompt pattern is linked to
  the corrected output so the next retrieval surfaces the fix rather than the
  mistake.  Untouched outputs emit nothing.

Every emitted entry is written as one JSON line with the full ingestion
schema::

    {
      "id": "ke_9f2c1ab7",
      "kind": "resolution",            # resolution | procedure | correction
      "trigger_pattern": {
        "embedding": [0.0, -0.13, ...], # dense vector of the trigger prompt
        "keywords": ["sql", "migration", "lock timeout"]
      },
      "content": "...",                 # failure_pattern -> resolution,
                                        # canonical procedure, or corrected output
      "source_task_id": "task_20240612_0141",
      "confidence": 0.5,
      "created_at": "2024-06-12T09:14:07Z",
      "hit_count": 0,
      "last_hit_at": null,
      "status": "candidate"             # candidate | promoted | archived
    }

``trigger_pattern`` always carries both forms so recall can use either: the
embedding for similarity search and the keyword list for the FTS5 index.
``kind`` records which extractor produced the entry; ``source_task_id`` is the
provenance link back to the task record it was distilled from.

Entry lifecycle is driven by retrieval, not by time spent in the store::

  * entries are written as ``status='candidate'`` and are only used for
    ranking hints, never injected into prompts on their own;
  * a **successful retrieval** (the entry was returned *and* the task it was
    injected into completed successfully) increments ``hit_count`` and stamps
    ``last_hit_at``; at the **3rd** successful retrieval the entry
    auto-promotes to ``status='promoted'`` and becomes eligible for
    retrieval-augmented prompting;
  * entries that sit for **90 days with ``hit_count == 0``** are auto-archived
    (``status='archived'``) by the sweeper: they stay in the JSONL for audit
    but drop out of both the FTS5 index and recall results.

The LRU-by-recency eviction described at the top of this document still
applies on top of archiving, so the knowledge base compounds without growing
without bound.

    from learning.ingest import KnowledgeExtractor, KnowledgeEntry

    extractor = KnowledgeExtractor(
        entries_path="data/knowledge_base/entries.jsonl",
        index_path="data/knowledge_base/index.db",
        recurrence_threshold=3,     # prompt hash must recur >= 3 times
        promote_after_hits=3,       # candidate -> promoted
        archive_after_days=90,      # 0 hits -> archived
    )

    # end-of-task: run all three extractors, normalize, persist, index
    for entry in extractor.extract(task_record):
        assert isinstance(entry, KnowledgeEntry)
        extractor.commit(entry)     # status='candidate' on write

    # retrieval bumps hit_count / last_hit_at and auto-promotes at 3 hits
    hits = extractor.recall("migration lock timeout", limit=5)

    # lifecycle sweep (also run nightly)
    extractor.sweep(now=None)       # promote / archive by hit_count + age

    # src/core/scheduler.py
    extractor.wire_into_scheduler(scheduler)   # runs once per completed task

Post-task extractor (``PostTaskExtractor``)
-------------------------------------------

The three extractors above are *conditional*: each one fires only when its
trigger pattern is present, so a quiet day of ordinary successful work can
leave the store empty.  ``PostTaskExtractor`` is the unconditional
counterpart.  It is registered in the task completion hook and runs for
**every finished task**, emitting exactly one ``KnowledgeEntry`` per task
result so that a 756-task day produces up to 756 candidate entries instead of
0.

Each entry carries the full shape of the task that produced it::

  * ``task_type``        -- the classifier label for the work (e.g.
                           ``db.migrate``, ``report.render``);
  * ``chain``            -- the tool/agent chain actually used, in order,
                           with the agent that invoked each step;
  * ``input_signature``  -- the normalized prompt hash plus the parameter
                           schema (names, types, required flags) with values
                           masked, so two calls that differ only in
                           identifiers still match;
  * ``duration``         -- wall-clock seconds for the whole task;
  * ``token_cost``       -- total tokens billed across the chain;
  * ``retry_count``      -- attempts beyond the first;
  * ``what_worked``      -- a one-line summary derived from the final output
                           (the closing action plus its verified effect), not
                           from the prompt.

Entries are appended to ``kb/entries.jsonl`` and **deduped on
``(task_type, input_signature)``**: a repeat of an already-seen task shape
does not add a line, it increments ``occurrences`` on the existing entry and
re-derives ``confidence`` upward from the observed success rate, so repeated
identical task shapes collapse into a single high-confidence entry rather
than a pile of near-duplicates.  A differing shape -- even one character of
schema drift -- is a new entry.

    from learning.ingest import PostTaskExtractor, KnowledgeEntry

    post_task = PostTaskExtractor(entries_path="kb/entries.jsonl")

    # the public surface: one task result in, one entry out
    entry = post_task.run(task_result)
    assert isinstance(entry, KnowledgeEntry)
    # entry.task_type, entry.chain, entry.input_signature, entry.duration,
    # entry.token_cost, entry.retry_count, entry.what_worked, entry.occurrences

    # registered in the task lifecycle as a non-blocking post

Automatic post-task extraction pipeline
---------------------------------------

Deduping keeps the store small, but it still needs *something* to extract
from the first task onward.  The automatic post-task extraction pipeline is
that path: it is wired into the task runner's ``on_success`` hook, so it runs
after **every successful task** with no manual curation and no human in the
loop.  It has two stages -- a cheap capture stage that runs inline, and a
consolidation stage that runs nightly.

Stage 1 -- capture (inline, after every successful task).  The runner
serializes a fixed record and appends it as one JSON line to
``data/knowledge/candidate_entries.jsonl``::

    {
      "task_prompt": "...",
      "tool_calls_used": ["fs.read", "sql.exec", "fs.write"],
      "tokens": 4821,
      "latency_ms": 12940,
      "final_output_hash": "sha256:1f9c...",
      "working_directory": "/repo/services/billing"
    }

The append is fire-and-forget and non-blocking: a failed write never fails the
task, and the capture path performs no clustering, no embedding, and no

Success-pattern extractor (``SuccessPattern