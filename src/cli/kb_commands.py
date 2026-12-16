#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) lifecycle management.

The knowledge base is the durable memory of the agent fleet: every recurring
success, every retrieved pattern, every confidence score lives here.  This
module exposes the operational interface used to search, grow, measure, and
retire that store, and it is the single source of truth the task planner uses
to ground its prompts in prior experience.

Subcommands
-----------
kb search "<query>" [-k N] [--json]
             Ranked retrieval over the store.  Each entry is scored by cosine
             similarity between its tokenised text and the query, and the
             top ``-k`` (default 5) entries are returned best-first with their
             similarity scores.  No network calls, no model downloads.
kb stats [--json]
             Prints the entry count, growth over the trailing 7 and 30 days,
             the top-20 clusters by aggregated ``seen_count``, and the
             stale-entry ratio (entries never seen since the last window).
kb consolidate [--min-seen 3] [--dry-run] [--json]
             Clusters entries by embedding similarity and asks an LLM to merge
             each cluster into one canonical rule.  Clusters smaller than
             ``--min-seen`` (default 3) are left alone; the canonical rule
             replaces the cluster members in place.
kb export [--format jsonl]
             Dumps the whole store.  ``jsonl`` (the only supported format)
             writes one JSON object per line to stdout.

Planner wiring
--------------
``plan_context()`` / ``inject_into_prompt()`` are the integration surface: the
task planner calls them to pull

`kb` CLI command group
----------------------
Six subcommands are exposed on the ``kb`` group:

    kb add <text> [--tags a,b] [--source manual]
    kb search <query> [--top-k 5]
    kb digest [--since 7d]
    kb stats
    kb promote <entry_id> --to system-prompt

``kb add`` appends a new entry (id, text, tags, source, timestamps) to the
JSONL store.  ``kb search`` ranks entries by token overlap and prints the
top ``--top-k`` (default 5).  ``kb stats`` reports the entry count, a tag
histogram

``kb search <query> --top-k 5``
    Returns the most relevant knowledge entries for ``<query>``.  Ranking
    combines embedding cosine similarity with a tag filter: when ``--tags``
    is supplied, only entries carrying at least one of the listed tags are
    candidates, and the similarity score is re-weighted by tag overlap.
    Results are printed best-first, one per line, showing ``task_id``,
    ``pattern``, and the entry's reuse count (``seen_count``)::

        $ kb search "retry flaky s3 upload" --top-k 5
        task_id   pattern                                  reuse
        kb_0182   retry_with_backoff_on_5xx                 41
        kb_0077   multipart_upload_chunk_8mb                28
        kb_0410   s3_head_before_put                        19
        kb_0233   exponential_jitter_retry                  12
        kb_0501   presign_url_cache_60s                      7

``kb digest --since 7d``
    Aggregates the trailing window of entries (``--since`` accepts ``7d``,
    ``30d``, ``24h``, or an ISO date) into a grouped report: the top 10
    recurring task patterns by occurrence count, the average duration per
    pattern, and a "suggested automation" list for any pattern occurring more
    than 20 times in the window::

        $ kb digest --since 7d
        KB digest — 1,284 entries in the last 7d
        Top recurring patterns
         1. retry_with_backoff_on_5xx      137x  avg 4.2s
         2. multipart_upload_chunk_8mb      96x  avg 11.8s
         3. s3_head_before_put              61x  avg 0.9s
         ...
        Suggested automation (>20 occurrences)
         - retry_with_backoff_on_5xx      137x  -> promote to retry policy
         - multipart_upload_chunk_8mb      96x  -> promote to upload helper
         - s3_head_before_put              61x  -> promote to preflight check

Wiring
------
Both commands are registered on the existing ``kb`` subparser/click group
alongside ``add``, ``stats``, and ``promote``::

    import click

    @kb.command("search")
    @click.argument("query")
    @click.option("--top-k", default=5, show_default=True, type=int)
    @click.option("--tags", default=None, help="comma-separated tag filter")
    @click.pass_obj
    def kb_search(ctx, query, top_k, tags):
        entries = ctx.store.search(query, top_k=top_k,
                                   tags=_split_tags(tags))
        click.echo(_format_search_rows(entries))

    @kb.command("digest")
    @click.option("--since", default="7d", show_default=True)
    @click.pass_obj
    def kb_digest(ctx, since):
        window = _parse_since(since)
        report = ctx.store.digest(window=window, top_n=10,
                                  automate_above=20)
        click.echo(_format_digest(report))

The argparse mirror is added in the same place::

    kb_sub = subparsers.add_parser("kb", help="knowledge-base commands")
    kb_actions = kb_sub.add_subparsers(dest="kb_cmd", required=True)

    p_search = kb_actions.add_parser("search", help="rank KB entries")
    p_search.add_argument("query")
    p_search.add_argument("--top-k", type=int, default=5)
    p_search.add_argument("--tags", default=None)
    p_search.set_defaults(func=cmd_kb_search)

    p_digest = kb_actions.add_parser("digest", help="windowed digest report")
    p_digest.add_argument("--since", default="7d")
    p_digest.set_defaults(func=cmd_kb_digest)

Triage, promotion, and garbage collection
-----------------------------------------
A second group of four subcommands covers the operational half of the KB
lifecycle — inspecting what the store actually holds, promoting a proven entry
into the live prompt, and retiring entries that have stopped earning their
keep::

    kb list [--min-confidence N] [--sort frequency|recency|confidence]
            [--limit N] [--format text|json]
    kb show <id>
    kb promote <id> --to prompts/system.md
    kb prune --older-than 30d --below-confidence 2 [--dry-run]

``kb list`` is a tabular dump of the highest-value knowledge entries.
``--min-confidence`` drops entries whose confidence score falls below the
threshold (default 0, i.e. no filtering), ``--sort`` orders the result by
``frequency`` (aggregated ``seen_count``, the default), ``recency`` (last
seen), or ``confidence``, and ``--limit`` caps the rows (default 20).
``--format json`` emits the same rows as a JSON array so the output can be
piped straight into ``jq`` from cron::

    $ kb list --min-confidence 0.7 --sort frequency --limit 4
    id        conf
    kb_0182   0.94
    kb_0077   0.91
    kb_0410   0.88
    kb_0233   0.83

Command group
-------------
The ``kb`` group is the single entry point for the knowledge base and ships
six subcommands::

    kb search <query> [--tags a,b] [--limit N]
    kb add --title <title> --body <body> [--tags a,b]
    kb promote <id> [--to-tier core|reference]
    kb prune --stale-days

Operator-facing command group
-----------------------------
The ``kb`` group is registered on the main CLI entrypoint and exposes exactly
four subcommands, covering retrieval, manual capture, promotion, and
retirement::

    kb search <query>
    kb add <text

Promotion, seeding, stats, and pruning
--------------------------------------
Four