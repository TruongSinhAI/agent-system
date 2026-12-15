"""Command-line entry point.

Command groups
--------------
``init``    scaffold a new workspace
``run``     execute a task with knowledge-base assistance
``status``  show workspace / index state
``kb``      knowledge-base maintenance and curation:
            ``kb stats``               entry count, top signatures and the mean
                                       run duration per category, plus the type
                                       distribution (``playbook`` / ``insight`` /
                                       ``rule``), mean confidence and the
                                       stale-entry ratio (entries idle for
                                       ``--stale-days``)
            ``kb search <query> --top-k 5``
                                       semantic + keyword lookup over KB entries:
                                       dense embeddings are fused with BM25
                                       keyword scores (reciprocal-rank fusion) so
                                       that exact terminology and paraphrases both
                                       surface; returns the top 5 entries with
                                       their confidence, type, source task and
                                       fused relevance score
            ``kb ingest <file.jsonl>`` bulk import of one entry per JSON line;
                                       malformed lines are skipped and reported,
                                       duplicates are merged by entry id
            ``kb prune --older-than 90d --min-score 0.5 [--dry-run]``
                                       reports entries older than N days whose
                                       confidence is below the threshold; with
                                       ``--dry-run`` it only lists the candidates,
                                       otherwise it archives them to
                                       ``knowledge/archive/`` (nothing is deleted).
                                       ``--stale-days`` is accepted as an alias of
                                       ``--older-than``
            ``kb export --format md``  generate a human-readable runbook from the
                                       blessed recipes, e.g.
                                       ``kb export --format md > docs/runbook.md``
            ``kb list [--type playbook|insight|rule] [--min-confidence 0.6]``
                                       enumerate KB entries, optionally filtered
                                       by entry type and by a minimum confidence
                                       threshold; prints id, type, confidence,
                                       ``times_applied``, age and a one-line
                                       summary per entry
            ``kb promote <entry_id> --confidence 0.9``
                                       manual human curation of an auto-mined
                                       entry: stamps the entry as curated and
                                       rewrites its confidence score, which makes
                                       it eligible for automatic prompt injection
            ``kb promote --min-reuse 3``  mark high-reuse recipes as "blessed" so
                                       they can be auto-injected into prompts
            ``kb query "<text>"``      semantic search over knowledge-base entries;
                                       prints the entry summary, the source task,
                                       ``times_applied`` and the ``task_type`` the
                                       entry applies to
            ``kb stats`` (insight view) total entries, entries per ``task_type``,
                                       the top 10 most-applied patterns and a
                                       "knowledge coverage gap" list of
                                       ``task_type`` values that appear often in
                                       the run history but have zero KB entries

Every ``kb`` subcommand accepts ``--json`` so the dashboard can consume the
output programmatically:

    python -m src.cli kb stats --json
    python -m src.cli kb list --type playbook --min-confidence 0.6
    python -m src.cli kb search "flaky http retry" --top-k 5
    python -m src.cli kb ingest knowledge/incoming.jsonl
    python -m src.cli kb prune --older-than 90d --min-score 0.5 --dry-run
    python -m src.cli kb promote kb_2f3a91 --confidence 0.9
    python -m src.cli kb prune --stale-days 90 --dry-run
    python -m src.cli kb query "how should I retry a flaky http call" \
        --task-type http --top-k 5 --json
    python -m src.cli kb promote --min-reuse 3
    python -m src.cli kb export --format md > docs/runbook.md

The ``kb`` group is registered in :func:`build_parser` alongside the existing
command groups via :func:`register_kb_commands`.

Automatic retrieval
-------------------
``kb search`` is wired into the agent's task-start hook: before the first model
call of every ``run``, the hook embeds the task description and injects the
top-3 matching KB entries into the system prompt, so the agent starts the task
with the most relevant ``playbook`` / ``insight`` / ``rule`` entries already in
context. Retrieval is best-effort -- if the index is empty or the embedding
backend is unavailable the hook degrades to an unmodified prompt rather than
failing the run. Use ``--no-kb-inject`` on ``run`` to opt out for a single task.

``kb`` curation pipeline
------------------------
The knowledge base grows through a distill -> review -> retrieve loop:

``kb distill [--since 7d] [--limit N]``
    Batch-generate *candidate* entries from the task logs. Runs are read from
    the workspace run history, filtered to the ``--since``