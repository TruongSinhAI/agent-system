Success-pattern extractor (``SuccessPattern

Knowledge-base auto-extraction pipeline
---------------------------------------

The capture path above records raw task records; this section is the pipeline
that turns them into knowledge with no human in the loop.  It is a post-task
hook: after **every completed task** the runner serializes a fixed record and
appends it as one JSON line to ``data/knowledge/raw_tasks.jsonl``::

    {
      "task_type": "db.migrate",
      "tool_calls_made": ["fs.read", "sql.exec", "fs.write"],
      "params_used": {"table": "<masked>", "dry_run": false},
      "token_cost": 4821,
      "duration_ms": 12940,
      "output_shape": {"rows": 3, "bytes": 2048, "exit": 0}
    }

The append is fire-and-forget and non-blocking: a failed write never fails the
task, and the hook performs no clustering, no embedding, and no dedup work
inline.

Automatic post-task extraction
------------------------------

Immediately after that append, the same hook runs an extraction pass::

    extract_knowledge(task_record)

It parses three things out of the finished task: the **inputs** (prompt plus
resolved parameters), the **final output**, and the **tool-call trace** in
order.  From those it emits **up to 3 candidate entries**, each shaped::

    {
      "key": "db.migrate.dry_run_false",
      "value": "fs.read -> sql.exec -> fs.write (dry_run=false)",
      "provenance_task_id": "task_20240601_0031",
      "confidence": 0.81,
      "tags": ["db", "migrate", "dry_run"]
    }

Candidates are deduplicated against the existing store with a
**normalized-key hash**: the key is lowercased, stripped of punctuation, and
tokenized before hashing, so ``DB.Migrate``, ``db-migrate`` and
``db migrate`` all collide onto the same bucket.  A candidate is inserted only
when ``confidence >= 0.7``, or when the same normalized key has already been
observed in **3 or more distinct tasks** regardless of score.

Candidates are written to ``data/knowledge/pending.jsonl`` rather than
straight into the store, and a nightly job in ``src/knowledge/promote.py``
promotes the accepted ones into the main store.

The store is capped at **5000 entries**; when the cap is hit, promotion evicts
LRU by ``last_accessed`` so cold patterns drop out before hot ones.

Consolidation runs nightly::

    python -m src.knowledge.extractor --consolidate

It clusters the raw log by **task_type signature** (the classifier label plus
the normalized ``params_used`` schema with values masked), collapses each
cluster into a single entry, and emits deduplicated entries into
``data/knowledge/entries.json``::

    {
      "id": "kb_4a71c2",
      "key": "db.migrate",
      "pattern": "fs.read -> sql.exec -> fs.write (dry_run=false)",
      "provenance_task_ids": ["task_20240601_0031", "task_20240609_0112"],
      "confidence": 0.78,
      "created_at": "2024-06-12T02:00:00Z",
      "hit_count": 0
    }

Deduplication is on ``key``: a cluster that already has an entry increments
``hit_count`` and appends its task ids to ``provenance_task_ids`` rather than
writing a second line.  ``confidence`` is re-derived from the observed success
rate of the cluster's members, so repeated identical task shapes collapse into
one high-confidence entry.

The store is seeded today by backfilling from the **1017 tasks already
executed**; the backfill walks the existing task log in chronological order
and feeds it through the same consolidation path, so historical clusters are
indistinguishable from newly captured ones.

Success-pattern extractor
-------------------------

On top of the nightly consolidation, ``SuccessPatternExtractor`` runs at
**end-of-day** and additionally **after every N = 50 completed tasks**, so a
busy day does not have to wait for the 02:00 job to learn from its own traces.

It groups successful task traces by the triple
``(task_type, tool_sequence, arg_signature)`` — the classifier label, the
ordered tool-call trace, and the masked argument shape — and keeps only
clusters with **>= 3 occurrences and 100% success**.  Each surviving cluster is
written as a knowledge entry::

    {
      "pattern_id": "sp_9f31c7",
      "task_type": "db.migrate",
      "canonical_steps": ["fs.read", "sql.exec", "fs.write"],
      "avg_latency_ms": 12940,
      "occurrence_count": 17,
      "first_seen": "2024-06-01T09:14:22Z",
      "last_seen": "2024-06-09T17:41:03Z",
      "confidence": 1.0
    }

Deduplication is by **hash of ``canonical_steps``**, not by task id or by
volume: a pattern seen a hundred times produces one entry whose
``occurrence_count`` climbs, so the KB grows with **distinct patterns, not raw
volume**.  Re-running the extractor over the same traces is therefore
idempotent.

The public surface is::

    extract(traces) -> list[KnowledgeEntry]

and it is wired into the task-completion hook in ``src/core/executor.py``,
which feeds the finished trace to the extractor and flushes on the 50-task
counter or at end-of-day.

CLI::

    kb add <key> <pattern>        # write an entry by hand
    kb list --min-hits 3          # entries with hit_count >= 3
    kb prune --stale-days 90      # drop entries with no hits for 90 days
    kb promote                    # promote pending.jsonl into the store

``kb prune`` is the manual counterpart to the sweeper described above: it
removes stale lines from ``entries.json`` while leaving the raw
``raw_tasks.jsonl`` log intact for re-consolidation.