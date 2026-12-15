Knowledge-base (kb) CLI and planner integration.

Provides the ``kb`` command group for inspecting and curating the knowledge base:

    kb list [--task-type X] [--limit N]
    kb search "<query>" [--top-k 5] [--task-type X]
    kb query "<natural language>" [--top-k 5] [--k 5]   # alias of search
    kb show <id>
    kb pin <id>
    kb unpin <id>
    kb promote <id>
    kb retire <id>
    kb review [--limit N]
    kb prune --older-than 90d --unused [--min-similarity 0.95] [--dry-run]
    kb backfill --days 7 [--dry-run]
    kb stats
    kb export --format md
    kb ingest --since 7d [--only-successes] [--include-near-misses] [--dry-run]
    kb cron install [--at 02:30] [--since 7d] [--only-successes]
              [--include-near-misses]
    kb cron show
    kb cron uninstall

``kb search`` is a hybrid retriever: it combines semantic (embedding) similarity
with lexical (BM25) keyword matching and returns the ``--top-k`` (default ``5``)
best entries together with their retrieval ``strategy``, ``confidence`` and
``use_count``; it falls back to BM25 when no embedding backend is available (or
when the backend raises).  Pinned entries are canonical templates for their task
type and are always retrieved first.

``kb promote`` / ``kb retire`` provide manual lifecycle control.  ``kb review``
walks the ``kb/pending/`` candidate queue interactively, showing each candidate
with its provenance and asking for approve / reject (approve promotes the
candidate into the curated KB, reject retires it).

``kb backfill --days N`` retroactively extracts entries from the last ``N`` days
(default ``7``) of task logs to seed the base when it starts out empty; it is
idempotent and honours ``--dry-run``, which reports what would be extracted and
written without touching the KB.  ``kb ingest`` is the incremental counterpart
that keeps the KB up to date thereafter.

``kb stats`` reports the entry count, category distribution, staleness (age and
last-used buckets) and the top-referenced entries, while ``kb export --format md``
renders the whole KB into a human-readable runbook digest for review.

``kb ingest`` backfills the KB from run logs: it walks the JSONL run logs under
``RUN_LOG_DIR`` (``KB_RUN_LOG_DIR``), selects runs newer than ``--since``
(default ``7d``), optionally restricted to successful runs
(``--only-successes``) or optionally widened to include near-miss runs
(``--include-near-misses``), and stores each qualifying run as a KB entry
carrying its plan summary and outcome.  Near-duplicate runs (cosine
similarity >= ``DEDUPE_MIN_SIMILARITY``) are folded into the

A focused ``kb`` subcommand group exposes four verbs for operator and dashboard
use::

    kb search <query> [--top-k N] [--min-occurrences N] [--json]
    kb add --intent <text> --playbook <json> [--json]
    kb promote <id> --to rules [--json]
    kb stats [--json]

``kb search`` runs a semantic search over the stored playbooks and prints, for
each hit, the intent, its occurrence count, the average duration and the stored
tool sequence; ``--top-k`` bounds the result set and ``--min-occurrences`` drops
playbooks that have been seen fewer than ``N`` times.  ``kb add`` is the manual
curation path, storing the ``--playbook`` JSON under the given ``--intent``.
``kb promote <id> --to rules`` lifts a high-occurrence playbook into a standing
rule file.  ``kb stats`` prints the entry count, the top-10 intents by frequency
and a coverage figure defined as (tasks matched to a playbook) / (total tasks).
Every verb accepts ``--json`` and emits a machine-readable object for dashboard
consumption.