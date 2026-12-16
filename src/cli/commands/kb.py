Command-line entry point.

Command groups
--------------
``init``    scaffold a new workspace
``run``     execute a task with knowledge-base assistance
``status``  show workspace / index state
``kb``      knowledge-base maintenance and curation:
            ``kb add <text> [--kind] [--tags]``
                                       create a new entry from free text on the
                                       command line; ``<text>`` is the recipe
                                       body, ``--kind`` classifies the entry
                                       (``recipe``, ``gotcha``, ``decision``;
                                       default ``recipe``) and ``--tags`` is a
                                       comma-separated tag list used by
                                       ``kb list --tag``
            ``kb add --signature <sig> --recipe <text> --tags a,b``
                                       create a new entry from the command line;
                                       ``--signature`` is the normalised task
                                       signature the recipe applies to,
                                       ``--recipe`` is the free-text procedure and
                                       ``--tags`` is a comma-separated tag list
                                       used by ``kb list --tag``
            ``kb list [--kind] [--tag] [--limit]``
                                       enumerate KB entries, optionally filtered
                                       by kind (``--kind``) or tag (``--tag``) and
                                       capped by ``--limit`` (default 50);
                                       ``--sort hits`` orders by
                                       ``hit_count`` descending (default is
                                       newest-first); prints id, signature, tags,
                                       confidence, ``hit_count``, age and a
                                       one-line recipe summary per entry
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
                                       tags, tier, confidence, ``hit_count``,
                                       first/last seen, the source task and the
                                       complete recipe body
            ``kb promote <id> --to core``
                                       move an entry between tiers: ``--to core``
                                       stamps the entry as a blessed/core recipe
                                       eligible for automatic prompt injection
                                       (``--to archive`` demotes it back)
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
            ``kb stats``               print the entry count, the hit-count
                                       distribution (how many entries have never
                                       been retrieved, 1-2 hits, 3-9 hits and
                                       10+ hits), the hit rate (share of entries
                                       retrieved at least once) and the average
                                       retrieved score, the top 10 entries by
                                       ``use_count``/``hit_count``, a staleness
                                       report (entries idle beyond
                                       ``--stale-days``, default 90), the number
                                       of stale entries, the growth rate over the
                                       last 7 and 30
                                       days, the number of entries created this
                                       week, the top 10 entries by ``hit_count``,
                                       the top 10 ``task_type``s by entry volume
                                       together with the median duration and
                                       median token cost per task_type, and the
                                       10 highest-frequency task signatures that
                                       have no matching entry -- the
                                       "coverage gaps"
            ``kb gaps --export gaps.md``
                                       render the uncovered-signature list as a
                                       markdown backlog (frequency, last seen and
                                       a checkbox per signature) for triage
            ``kb ingest <file.jsonl>`` bulk import of one entry per JSON line;
                                       malformed lines are skipped and reported,
                                       duplicates are merged by entry id
            ``kb prune --older-than 90d [--unused] [--min-hits 0] [--dry-run]``
                                       reports entries older than N days whose
                                       confidence is below the threshold or whose
                                       ``hit_count`` is below ``--min-hits``
                                       (default 0, i.e. every stale entry
                                       qualifies); ``--unused`` restricts the
                                       sweep to entries never retrieved
                                       (``hit_count == 0``); with ``--dry-run`` it
                                       only lists the candidates, otherwise it
                                       archives them to ``knowledge/archive/``
                                       (nothing is deleted). ``--stale-days`` is
                                       accepted as an alias of ``--older-than``
            ``kb export --format json``
                                       serialise the whole knowledge base as a
                                       single JSON document (entry count plus one
                                       object per entry with id, signature, tags,
                                       confidence, ``hit_count``, tier,
                                       ``task_type``, duration, token cost and
                                       recipe body) for backup or for feeding an
                                       external analyst
            ``kb export --format md``
                                       generate a human-readable runbook from the
                                       blessed recipes (``md`` is an alias of
                                       ``markdown``), e.g.
                                       ``kb export --format md > docs