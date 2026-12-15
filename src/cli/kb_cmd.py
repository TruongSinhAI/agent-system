Knowledge-base (kb) CLI and planner integration.

Provides the ``kb`` command group for inspecting and curating the knowledge base:

    kb list [--task-type X] [--limit N]
    kb search "<query>" [--top-k 5] [--task-type X]
    kb query "<natural language>" [--top-k 5] [--k 5]   # alias of search
    kb show <id>
    kb pin <id>
    kb unpin <id>
    kb promote <id>
    kb promote <task_id>                                # write a trace into the KB
    kb retire <id>
    kb decay --older-than 90d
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

The ``kb`` subcommand group additionally exposes the following verbs::

    kb query "<text>" [--top-k 5]
    kb promote <task_id>
    kb decay --older-than 90d
    kb stats

``kb query "<text>" --top-k 5`` returns the matching entries, each annotated with
its ``hit_count`` and ``confidence``, ranked by retrieval score.  ``kb promote
<task_id>`` manually writes a finished trace into the KB, seeding an entry from a
task that the automatic ingest path missed.  ``kb decay --older-than 90d``
down-ranks stale entries (reducing their ranking weight rather than deleting
them) so that aged guidance recedes behind recently validated entries.
``kb stats`` reports the entry count, coverage broken down by task type, and the
top-hit versus never-hit entries.

``kb query`` is wired into the agent's planner: before emitting a plan, the
planner runs a ``kb query`` against the task description and injects the
returned entries as a "prior successful approaches" block, so the model sees the
highest-confidence, most-hit precedents for the task at hand.

A further ``kb`` subcommand group covers recipe inspection, promotion and
pruning::

    kb list [--intent-class X] [--limit N]
    kb search <query>
    kb promote <entry_id>
    kb stats
    kb prune --older-than 90d

``kb list [--intent-class X] [--limit N]`` prints the curated recipes, each
line showing its usage count and last-used timestamp; ``--intent-class``
restricts the listing to one intent class and ``--limit`` caps the number of
rows.  ``kb search <query>`` scores the recipes with BM25 over the titles and
tool sequences recorded in ``entries.yaml`` and prints the best matches.
``kb promote <entry_id>`` manually promotes a jsonl record into the curated set,
bypassing the automatic ingest path.  ``kb stats`` reports the entry count
broken down by ``intent_class``, the top-10 recipes by frequency and the KB age
in days.  ``kb prune --older-than 90d`` archives stale entries to
``knowledge/archive/`` rather than deleting them, so aged guidance stays
recoverable.

``kb stats`` is wired into the existing daily report, so KB growth (new entries
per day, plus the by-``intent_class`` breakdown and KB age) is a visible metric
alongside the other daily figures.

A ``kb`` command group is registered in the main argparse/click entrypoint
alongside the existing commands, exposing four subcommands::

    kb ingest --since 7d
    kb stats
    kb promote --min-hits 3
    kb export --format markdown --out docs/playbook.md

``kb ingest --since 7d`` backfills the KB from historical telemetry, scanning
the run logs for the last ``N`` days and appending every qualifying run as a new
entry.  ``kb stats`` prints the entry count, the top-10 entries by
``hit_count`` and the coverage percentage of task types (the share of task types
that have at least one matching KB entry).  ``kb promote --min-hits 3`` moves
every entry whose ``hit_count`` is at least ``3`` into the playbook, promoting
frequently reused guidance into the standing procedure set.
``kb export --format markdown --out docs/playbook.md`` serialises the KB as a
Markdown playbook and writes it to the given path, producing a reviewable
document of the current curated guidance.

A ``kb`` subcommand group with four verbs is registered in the main
argparse/click entrypoint alongside the existing commands::

    kb seed [--days 30]
    kb query <text> [--top-k 5]
    kb stats
    kb prune --stale-days 90

``kb seed`` backfills entries from the last ``30`` days of task logs using the
new extractor, so a fresh install starts from a populated base instead of an
empty one.  ``kb query <text> --top-k 5`` performs BM25 retrieval with an
optional embedding backend for hybrid ranking and prints, for each hit, the
entry, its occurrence count and its confidence.  ``kb stats`` reports the entry
count broken down by ``task_type``, the top 10 most-reused entries and the stale
entries older than ``30`` days.

A ``kb`` subcommand group with four commands is registered in the main
argparse/click entrypoint alongside the existing commands::

    kb add --text "..." --tags a,b --source manual
    kb search <query> [--k 5]
    kb promote --task-id <id>
    kb