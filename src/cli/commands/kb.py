```python
"""Command-line entry point.

Command groups
--------------
``init``    scaffold a new workspace
``run``     execute a task with knowledge-base assistance
``status``  show workspace / index state
``kb``      knowledge-base maintenance and curation:
            ``kb stats``               total entries, entries by category,
                                       reuse_count distribution, avg entries/day,
                                       oldest / newest entry
            ``kb search <query>``      top-5 semantic matches with their recipes
                                       and reuse counts
            ``kb promote --min-reuse 3``  mark high-reuse recipes as "blessed" so
                                       they can be auto-injected into prompts
            ``kb export --format md``  generate a human-readable runbook from the
                                       blessed recipes, e.g.
                                       ``kb export --format md > docs/runbook.md``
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
    python -m src.cli kb search "flaky http retry"
    python -m src.cli kb query "how should I retry a flaky http call" \
        --task-type http --top-k 5 --json
    python -m src.cli kb promote --min-reuse 3
    python -m src.cli kb export --format md > docs/runbook.md

The ``kb`` group is registered in :func:`build_parser` alongside the existing
command groups via :func:`register_kb_commands`.

``kb`` curation pipeline
------------------------
The knowledge base grows through a distill -> review -> retrieve loop:

``kb distill [--since 7d] [--limit N]``
    Batch-generate *candidate* entries from the task logs. Runs are read from
    the workspace run history, filtered to the ``--since``