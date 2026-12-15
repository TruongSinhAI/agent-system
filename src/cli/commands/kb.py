Command-line entry point.

Command groups
--------------
``init``    scaffold a new workspace
``run``     execute a task with knowledge-base assistance
``status``  show workspace / index state
``kb``      knowledge-base maintenance and curation:
            ``kb add --signature <sig> --recipe <text> --tags a,b``
                                       create a new entry from the command line;
                                       ``--signature`` is the normalised task
                                       signature the recipe applies to,
                                       ``--recipe`` is the free-text procedure and
                                       ``--tags`` is a comma-separated tag list
                                       used by ``kb list --tag``
            ``kb list [--tag X] [--sort hits]``
                                       enumerate KB entries, optionally filtered
                                       by tag; ``--sort hits`` orders by
                                       ``hit_count`` descending (default is
                                       newest-first); prints id, signature, tags,
                                       confidence, ``hit_count``, age and a
                                       one-line recipe summary per entry
            ``kb search '<query>' --top-k 5``
                                       BM25 keyword or embedding search over KB
                                       entries and prints the similarity score
                                       alongside every hit: dense embeddings are
                                       fused with BM25 keyword scores
                                       (reciprocal-rank fusion) so that exact
                                       terminology and paraphrases both surface;
                                       returns the top N entries (``--top-k``,
                                       default 5) with their similarity score,
                                       confidence, type, ``task_id``, the number
                                       of occurrences of the matched terms and
                                       tags; doubles as a live retrieval preview
                                       -- the same scorer the task-start hook
                                       uses, so what is printed here is exactly
                                       what would be injected into the prompt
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
                                       10+ hits), the number of stale entries
                                       (idle beyond ``--stale-days``, default 90),
                                       the growth rate over the last 7 and 30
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
            ``kb prune --older-than 90d --min-hits 0 [--dry-run]``
                                       reports entries older than N days whose
                                       confidence is below the threshold or whose
                                       ``hit_count`` is below ``--min-hits``
                                       (default 0, i.e. every stale entry
                                       qualifies); with ``--dry-run`` it only
                                       lists the candidates, otherwise it archives
                                       them to ``knowledge/archive/`` (nothing is
                                       deleted). ``--stale-days`` is accepted as
                                       an alias of ``--older-than``
            ``kb export --format markdown``
                                       generate a human-readable runbook from the
                                       blessed recipes (``md`` is an alias of
                                       ``markdown``), e.g.
                                       ``kb export --format markdown > docs/runbook.md``
            ``kb export --format json``
                                       serialise the whole knowledge base as a
                                       single JSON document (entry count plus one
                                       object per entry with id, signature, tags,
                                       confidence, ``hit_count``, tier,
                                       ``task_type``, duration, token cost and
                                       recipe body) for backup or for feeding an
                                       external analyst
            ``kb export --format jsonl --out <path>``
                                       emit every entry as one JSON object per
                                       line (id, signature, tags, confidence,
                                       ``hit_count``, ``task_type``, duration,
                                       token cost, recipe body) for feeding an
                                       external analyst; the file is created or
                                       truncated and the entry count is printed
            ``kb digest --since 7d``   cluster the entries created since ``--since``
                                       by ``task_type`` and emit the 3 most
                                       frequent tool-call sequences per cluster
                                       plus any ``task_type`` whose median
                                       duration rose by more than 25%
                                       week-over-week (flagged as a regression)
            ``kb promote --min-reuse 3``  mark high-reuse recipes as "blessed" so
                                       they can be auto-injected into prompts
            ``kb query "<text>"``      semantic search over knowledge-base entries;
                                       prints the entry summary, the source task,
                                       ``hit_count`` and the ``task_type`` the
                                       entry applies to

Every ``kb`` subcommand accepts ``--json`` so the dashboard can consume the
output programmatically, and every subcommand also prints a single one-line
summary on stdout (action taken, entry ids touched and the resulting counts) so
the output can be piped straight into a daily report without further parsing.

    python -m src.cli kb add --signature "http.retry.flaky" --recipe "retry with jittered backoff" --tags http,retry
    python -m src.cli kb list --tag http --sort hits
    python -m src.cli kb search "flaky http retry" --top-k 5
    python -m src.cli kb promote kb_2f3a91 --to core
    python -m src.cli kb reject kb_7c04d2 --reason "superseded by kb_2f3a91"
    python -m src.cli kb archive --stale-days 90
    python -m src.cli kb stats
    python -m src.cli kb gaps --export gaps.md
    python -m src.cli kb ingest knowledge/incoming.jsonl
    python -m src.cli kb prune --older-than 90d --min-hits 0 --dry-run
    python -m src.cli kb digest --since 7d
    python -m src.cli kb export --format json > knowledge/export.json
    python -m src.cli kb export --format jsonl --out knowledge/export.jsonl
    python -m src.cli kb promote --min-reuse 3
    python -m src.cli kb query "how should I retry a flaky http call" \
        --task-type http --top-k 5 --json
    python -m src.cli kb export --format markdown > docs/runbook.md

The ``kb`` group is registered in :func:`build_parser` alongside the existing
command groups via :func:`register_kb_commands`.

Automatic retrieval
-------------------
``kb search`` is wired into the agent