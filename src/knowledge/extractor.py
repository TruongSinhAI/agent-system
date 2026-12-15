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

CLI::

    kb add <key> <pattern>        # write an entry by hand
    kb list --min-hits 3          # entries with hit_count >= 3
    kb prune --stale-days 90      # drop entries with no hits for 90 days

``kb prune`` is the manual counterpart to the sweeper described above: it
removes stale lines from ``entries.json`` while leaving the raw
``raw_tasks.jsonl`` log intact for re-consolidation.