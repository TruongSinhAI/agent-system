"""Automatic post-task capture for the knowledge base.

Every completed task is funnelled through :func:`on_task_complete`, which
normalises the task payload and appends **exactly one** capture record to
``knowledge/entries.jsonl``.  No manual curation is required: the knowledge
base grows from zero entries purely as a side effect of the task lifecycle.

Record schema
-------------
``task_id``, ``timestamp``, ``intent_class``, ``tool_sequence``,
``args_hash``, ``duration_ms``, ``token_cost``, ``retry_count``,
``output_shape``.

The JSONL file is the append-only source of truth.  A SQLite index
(``data/knowledge/index.sqlite``) with an FTS5 table over ``intent_class``
and ``tool_sequence`` is rebuilt nightly (and on demand via
:py:meth:`Collector.rebuild_index`) so that lookups are cheap.

Post-task collector
-------------------
The knowledge base was observed to hold 0 entries despite 699 successful
tasks in a single day: every capture was being discarded by the
interestingness gate.  :class:`PostTaskCollector` is the unconditional hook
that fixes this.  It runs after **every** task completion and appends a
structured record to ``knowledge/entries.jsonl`` carrying:

* ``task_signature``,
* ``input_summary``,
* ``tool_call_sequence``,
* ``duration_ms``,
* ``token_cost``,
* ``output_artifact_paths``,
* ``outcome`` (``success`` / ``failure``).

Records are deduplicated on ``task_signature``: a repeated identical task
increments ``seen_count`` and refreshes ``last_success_at`` on the existing
row instead of appending a new one.  The collector is wired into the task
runner's ``finally`` block so it fires on success **and** failure, and a
nightly compaction job promotes every signature whose ``seen_count`` has
reached :data:`PROMOTE_MIN_SEEN_COUNT` into durable
``knowledge/entries/*.md`` files.

Interestingness gate
--------------------
Not every task deserves a record.  :func:`interestingness` scores a candidate
capture and only records it when the score clears
:data:`INTERESTINGNESS_THRESHOLD`.  A candidate is interesting when any of:

* its ``tool_sequence`` has never been seen before (novel sequence),
* its ``duration_ms`` exceeds the p95 of recently recorded durations,
* its ``intent_class`` has been observed fewer than
  :data:`INTENT_SEEN_THRESHOLD` times.

This keeps the KB from filling with near-duplicates of routine work while
still capturing novel, slow, or rare-intent tasks.  The gate applies only to
:class:`Collector`; :class:`PostTaskCollector` never gates.

Nightly compaction
------------------
:func:`compact` clusters recorded entries by ``(intent_class, tool_sequence)``
and promotes every cluster with at least :data:`COMPACTION_MIN_OCCURRENCES`
occurrences into the curated ``knowledge/entries.yaml`` file, each cluster
emitted as a canonical ``proven recipe`` block (intent, tool order, argument
hashes, median duration/token cost, retry budget, output shape, occurrence
count, first/last seen).  Compaction is idempotent: re-running it rewrites
the curated file from the full JSONL history.

:py:meth:`PostTaskCollector.promote` is the signature-level counterpart: each
signature with ``seen_count >= :data:`PROMOTE_MIN_SEEN_COUNT`` is written to
``knowledge/entries/<slug>.md`` as a durable recipe, and the promoted set is
tracked in ``knowledge/entries/.promoted.json`` so promotion stays idempotent.

Auto-capture pipeline
---------------------
:class:`KnowledgeCollector` is the unconditional success-branch hook.  Every
successful task result is hashed over the tuple
``(task_signature, tool_sequence, resolved_parameters, duration_ms)`` to form
a ``recipe_hash``; observations are accumulated in
``knowledge/playbooks.jsonl``.  Once the same signature has been observed
:data:`AUTO_CAPTURE_MIN_OBSERVATIONS` times, a canonical ``playbook`` entry is
written to the knowledge base carrying ``signature``, ``winning_recipe`` (the
lowest-duration observed recipe), ``avg_duration``, ``success_count`` and
``last_used``.  It is called from the task executor's success branch::

    from src.core.knowledge import KnowledgeCollector

    KnowledgeCollector().record(task_result)

A nightly ``kb dedupe`` job (:py:meth:`KnowledgeCollector.dedupe`, scheduled
by :class:`NightlyDeduper`) merges near-duplicate signatures whose normalised
token similarity reaches :data:`DEDUPE_SIMILARITY_THRESHOLD`, folding the
loser's counters into the winner and rewriting the playbook file.

Post-task extraction hook
-------------------------
:class:`PostTaskExtractor` is the cheap extraction pass that runs after every
**successful** task.  It writes one :class:`KnowledgeEntry` per task carrying
``task_signature``, ``intent``, ``tool_sequence``, ``params_that_worked``,
``duration_ms``, ``token_cost`` and ``tags[]`` into the SQLite knowledge base
at ``data/kb.sqlite``, table ``knowledge_entries``.  The pass is deliberately
cheap - it reads only the fields already present on the task result and
performs a single parameterised ``INSERT``, so it adds no measurable latency
to the completion path.

It is triggered from the existing task-completion callback
(:func:`on_task_complete`, via :func:`install_post_task_extractor`), so all
789 daily tasks begin accumulating entries with no manual curation and no
additional wiring::

    from src.core.knowledge import install_post_task_extractor

    install_post_task_extractor(task_runner)

Two controls govern what is written and what is promoted:

* ``dry_run`` - when :py:meth:`PostTaskExtractor.record` is called with
  ``dry_run=True`` the entry is scored and logged but **not** persisted; the
  SQLite file is untouched.  This is the default for
  :func:`install_post_task_extractor` until the allowlist is tuned.
* ``allowlist`` - a per-task-type allowlist
  (:data:`EXTRACTION_ALLOWLIST`) naming the task types eligible for capture.
  Only tasks whose ``task_type`` appears in the allowlist are recorded; an
  empty allowlist means "capture everything".

Promotion to ``verified``
-------------------------
An entry is written with ``status='candidate'``.  :func:`promote_verified`
then scans the last :data:`VERIFICATION_WINDOW_DAYS` (30) days of
``knowledge_entries`` and promotes a candidate to ``status='verified'`` once
:data:`VERIFICATION_MIN_SIMILAR_SIGNATURES` (2) or more *similar* signatures
have been observed for the same task type - similarity being the normalised
token overlap between ``task_signature`` values, thresholded at
:data:`SIGNATURE_SIMILARITY_THRESHOLD`.  Promotion is idempotent and never
demotes an existing ``verified`` row; it is scheduled nightly alongside the
compaction and dedupe jobs.

Wiring
------
Register the hook once, at executor construction time::

    from src.core.executor import Executor
    from src.core.knowledge import install

    install(Executor)          # or install(executor_instance)

``install`` attaches :func:`on_task_complete` to the executor's completion
callbacks (``on_task_complete`` / ``on_complete`` / ``_fire_complete``) and
to the ``TaskResult`` post-processing path, so every finished task lands in
the knowledge base without further plumbing.  :func:`install` also schedules
the nightly compaction job via :class:`NightlyCompactor`.

:func:`install_post_task_collector` performs the unconditional wiring: it
wraps the runner's task entry point in a ``try``/``finally`` so the capture
fires on success and failure alike, and schedules the nightly promotion job::

    from src.core.knowledge import install_post_task_collector

    install_post_task_collector(task_runner)

:func:`install_auto_capture` wires :meth:`KnowledgeCollector.record` into the
executor's success branch and schedules the nightly ``kb dedupe`` job::

    from src.core.knowledge import install_auto_capture

    install_auto_capture(executor)

:func:`install_post_task_extractor` wires :meth:`PostTaskExtractor.record`
into the same completion callback (success branch only), honours the
``dry_run`` flag and the task-type allowlist, and schedules the nightly
:func:`promote_verified` job::

    from src.core.knowledge import install_post_task_extractor

    install_post_task_extractor(
        task_runner,
        dry_run=False,
