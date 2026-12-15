"""Knowledge-base (kb) CLI and planner integration.

Provides the ``kb`` command group for inspecting and curating the knowledge base:

    kb list [--task-type X] [--limit N]
    kb search "<query>" [--task-type X]
    kb query "<natural language>" [--top-k 5] [--k 5]
    kb show <id>
    kb pin <id>
    kb unpin <id>
    kb promote <id>
    kb retire <id>
    kb prune --older-than 90d --unused [--min-similarity 0.95] [--dry-run]
    kb stats
    kb export --format markdown
    kb ingest --since 7d [--only-successes] [--include-near-misses] [--dry-run]
    kb cron install [--at 02:30] [--since 7d] [--only-successes]
              [--include-near-misses]
    kb cron show
    kb cron uninstall

``kb search`` performs lexical (BM25) search over stored entries.  ``kb query``
embeds the natural-language query and returns the most similar KB entries
together with their retrieval ``strategy``, ``confidence`` and ``use_count``;
it falls back to BM25 when no embedding backend is available (or when the
backend raises).  Pinned entries are canonical templates for their task type
and are always retrieved first.

``kb promote`` / ``kb retire`` provide manual lifecycle control, ``kb stats``
reports entry counts, top task types, average confidence and the number of
entries pending review, and ``kb export`` renders the whole KB into a
human-reviewable digest.

``kb ingest`` backfills the KB from run logs: it walks the JSONL run logs under
``RUN_LOG_DIR`` (``KB_RUN_LOG_DIR``), selects runs newer than ``--since``
(default ``7d``), optionally restricted to successful runs
(``--only-successes``) or optionally widened to include near-miss runs
(``--include-near-misses``), and stores each qualifying run as a KB entry
carrying its plan summary and outcome.  Near-duplicate runs (cosine
similarity >= ``DEDUPE_MIN_SIMILARITY``) are folded into the