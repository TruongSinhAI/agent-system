Command-line entry point.

Command groups
--------------
``init``    scaffold a new workspace
``run``     execute a task with knowledge-base assistance
``status``  show workspace / index state
``kb``      knowledge-base maintenance and curation:
            ``kb add <text> [--kind] [--tags] [--scope S] [--trigger T] [--lesson L]``
                                       create a new entry from free text on the
                                       command line; ``<text>`` is the recipe
                                       body, ``--kind`` classifies the entry
                                       (``recipe``, ``gotcha``, ``decision``;
                                       default ``recipe``) and ``--tags`` is a
                                       comma-separated tag list used by
                                       ``kb list --tag``; ``--scope`` files the
                                       entry under a named scope (``task_type``,
                                       repo, toolchain), ``--trigger`` records
                                       the condition that should fire the entry
                                       and ``--lesson`` the one-line rule derived
                                       from it
            ``kb add --signature <sig> --recipe <text> --tags a,b``
                                       create a new entry from the command line;
                                       ``--signature`` is the normalised task
                                       signature the recipe applies to,
                                       ``--recipe`` is the free-text procedure and
                                       ``--tags`` is a comma-separated tag list
                                       used by ``kb list --tag``
            ``kb harvest --since 7d --min-confidence 0.6``
                                       batch-extract candidate entries from
                                       ``task_log.jsonl`` into the knowledge base:
                                       ``--since`` bounds the sweep to records no
                                       older than N days (default 7d) and
                                       ``--min-confidence`` drops candidates whose
                                       extracted confidence is below the threshold
                                       (default 0.6); candidates are queued as
                                       ``status: pending`` for ``kb review`` and
                                       duplicates are merged by entry id
            ``kb review --status pending``
                                       interactive accept/reject/edit queue for
                                       low-confidence candidates: ``--status``
                                       selects the queue (``pending``,
                                       ``accepted``, ``rejected``; default
                                       ``pending``); each candidate is shown with
                                       its signature, recipe body, tags and
                                       confidence and can be accepted, rejected
                                       (with a free-text reason) or edited in
                                       place before the queue advances
            ``kb list [--kind] [--tag] [--scope S] [--limit] [--sort hits]``
                                       enumerate KB entries, optionally filtered
                                       by kind (``--kind``), tag (``--tag``) or
                                       scope (``--scope``) and capped by
                                       ``--limit`` (default 50); ``--sort hits``
                                       orders by ``hit_count`` descending
                                       (default is newest-first); prints id,
                                       signature, scope, tags, confidence,
                                       ``hit_count``, age and a one-line recipe
                                       summary per entry
            ``kb search '<query>' [-k N] [--min-score 0.6]``
                                       BM25 keyword search plus optional embedding
                                       rerank over ``kb/entries/``; dense
                                       embeddings are fused with BM25 keyword
                                       scores (reciprocal-rank fusion) so that
                                       exact terminology and paraphrases both
                                       surface; returns the top N entries
                                       (``-k``/``--top-k``, default 5) whose score
                                       is at or above ``--min-score`` (default
                                       0.6) with their similarity score,
                                       confidence, type, ``task_id``, the number
                                       of occurrences of the matched terms and
                                       tags; doubles as a live retrieval preview
                                       -- the same scorer the task-start hook
                                       uses, so what is printed here is exactly
                                       what would be injected into the prompt
            ``kb show <id>``           print one entry in full: signature, kind,
                                       scope, tags, tier, confidence,
                                       ``hit_count``, trigger, lesson,
                                       first/last seen, the source task and the
                                       complete recipe body
            ``kb promote <id> --to core``
                                       move an entry between tiers: ``--to core``
                                       stamps the entry as a blessed/core recipe
                                       eligible for automatic prompt injection
                                       and raises its confidence, which also
                                       exempts it from ``kb prune``;
                                       ``--to archive`` demotes it back
            ``kb retire <id>``         retire an entry in place: it is flagged
                                       retired so retrieval skips it and
                                       ``kb list`` hides it by default, but the
                                       body and history are kept for audit
            ``kb reject <id> --reason '<text>'``
                                       retire an entry without archiving it: the
                                       entry is marked rejected, the free-text
                                       ``--reason`` is stored on the entry for
                                       later audit, and the entry stops being
                                       considered by retrieval and by
                                       ``kb export``
            ``kb archive --stale-days 90``
                                       archive every entry idle for more than N
                                       days to ``knowledge/archive/`` (nothing is
                                       deleted; the default window is 90 days);
                                       prints the archived ids
            ``kb stats``               print the entry count, the hit rate, the
                                       top-10 most-used keys (by
                                       ``use_count``/``hit_count``) and a
                                       staleness histogram (entries bucketed by
                                       idle age), plus the stale-entry list
                                       (entries idle for more than 30 days with
                                       ``hit_count == 0``), the hit-count
                                       distribution (how many entries have never
                                       been retrieved, 1-2 hits, 3-9 hits and
                                       10+ hits), the average retrieved score, a
                                       staleness report (entries idle beyond
                                       ``--stale-days``, default 90), the number
                                       of stale entries, the growth rate over the
                                       last 7 and 30
                                       days, the number of entries created this
                                       week, the top 10 entries by ``hit_count``,
                                       the top 10 ``task_type``s by entry volume
                                       together with the median duration and
                                       median token cost per task_type, and the
                                       10