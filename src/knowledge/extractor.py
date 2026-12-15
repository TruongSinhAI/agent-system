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

Success-pattern extraction (nightly)
------------------------------------

The three extractors above are event-driven and only ever look at one task
record at a time.  ``SuccessPatternExtractor`` is the batch counterpart: it
runs **once per night** over the whole task store and mines the tasks that
worked, so that repeatable wins are captured as first-class knowledge rather
than being rediscovered by hand.

Clustering is by the pair ``(intent_embedding, tool_sequence)`` -- the dense
vector of the task's intent prompt plus the ordered tool-call sequence,
normalized for argument names.  A cluster is kept only when it has
**>= 3 occurrences and a 100% success rate** across those occurrences; a
single failure anywhere in the cluster disqualifies it, since a pattern that
occasionally breaks is not yet a pattern worth injecting.  Surviving clusters
are emitted as typed entries::

  * ``pattern``  -- the reusable tool sequence itself: the ordered steps with
    their normalized argument schemas, so a later task can replay the exact
    call chain instead of re-deriving it;
  * ``template`` -- the winning prompt/output skeleton, with the varying parts
    masked as ``{variables}`` (identifiers, paths, timestamps, literals), so
    the skeleton can be re-filled for a new instance of the same intent;
  * ``stat``     -- the measured **median latency and median cost per task
    type** for the cluster, used as the baseline that the latency check in
    ``ResolutionExtractor`` compares against.

Entries are stored as JSONL at ``data/kb/patterns.jsonl`` -- deliberately a
separate store from ``entries.jsonl``, because patterns are derived from many
tasks at once and are re-derived nightly rather than appended per event::

    {
      "id": "sp_41b7e0c9",
      "type": "pattern",               # pattern | template | stat
      "intent": [0.02, 0.44, ...],     # intent_embedding of the cluster
      "steps": ["db.migrate", "db.verify", "db.commit"],
      "template": "migrate {table} with {strategy} under {lock_window}",
      "sample_task_ids": ["task_20240612_0141", "task_20240618_0902",
                          "task_20240621_1130"],
      "occurrences": 7,
      "first_seen": "2024-06-12T09:14:07Z",
      "last_seen": "2024-06-21T11:30:44Z",
      "confidence": 0.83
    }

``confidence`` is derived from cluster size and tightness (how tightly the
member intent embeddings cluster around their centroid), not from recency.
The store is **capped at 500 entries**; when a nightly run would exceed the
cap, the least-used entries are evicted **LRU by ``occurrences``** -- ties
broken by oldest ``last_seen`` -- so the patterns that keep paying off
survive and the one-shot wins fall off.

    from learning.ingest import SuccessPatternExtractor

    patterns = SuccessPatternExtractor(
        tasks_path="data/tasks/records.jsonl",
        patterns_path="data/kb/patterns.jsonl",
        min_occurrences=3,        # cluster must occur >= 3 times
        require_clean=True,       # 100% success rate across occurrences
        max_entries=500,          # LRU eviction by occurrences past this
    )

    # nightly job: cluster, filter, emit typed entries, evict to cap
    emitted = patterns.run()      # [{id, type, ...}, ...