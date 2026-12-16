`kb distill` — trace mining into the knowledge base
----------------------------------------------------

``kb distill [--since 7d] [--min-support 3] [--dry-run]``

Mines successful task traces and emits candidate knowledge entries.

Implementation:

1. read traces from ``data/traces/*.json``;
2. keep only successful tasks, restricted to those newer than the
   ``--since`` window (default ``7d``);
3. group by the tuple ``(task_type, tool_sequence,
   normalized_input_signature)``;
4. for any cluster with support ``>= --min-support`` (default 3) emit a
   candidate knowledge entry:

   ``{id, kind: 'heuristic', claim: '<one-sentence rule derived from the dominant tool sequence>', evidence: [task_ids], support, confidence: support/total_in_cluster, created_at, status: 'pending_review'}``;

5. write candidates to ``data/knowledge/candidates.jsonl``;
6. print a table of the emitted candidates (id, task type, support,
   confidence, claim).

Flags:

* ``--since 7d`` — restrict mining to traces newer than the given window;
* ``--min-support 3`` — minimum cluster support required to emit a
  candidate;
* ``--dry-run`` — compute the clusters and print the table without
  writing to ``data/knowledge/candidates.jsonl``.

Curation
--------

Two companion subcommands curate the candidate pool:

    kb promote <id>
    kb reject <id> --reason <text>

``kb promote <id>`` moves the candidate with that id from
``data/knowledge/candidates.jsonl`` into ``data/knowledge/base.json``.

``kb reject <id> --reason <text>`` discards the candidate and appends a
record to ``data/knowledge/rejections.jsonl`` containing the id, the
claim, and the supplied ``--reason``, so that the same claim is not
re-proposed by later ``kb distill`` runs.

``kb distill`` — nightly playbook distillation
----------------------------------------------

``kb distill [--since 7d] [--min-support 3] [--dry-run]``

Registered as a subcommand in ``src/cli/__main__.py`` alongside the
existing commands and scheduled to run nightly via cron:

    0 2 * * *  cd /srv/kb && kb distill --since 7d --min-support 3

Reads ``knowledge/base.jsonl`` and clusters records by
``trigger_signature``. For each cluster it derives a playbook entry and
emits three artifacts:

1. ``knowledge/playbooks.md`` — human-readable top-20 recurring
   patterns, ordered by support, each with its trigger signature, the
   dominant tool sequence, a one-sentence rule, and the supporting task
   ids;
2. ``knowledge/stale.json`` — playbook entries unused for 30 days, as a
   JSON array of ``{id, playbook, last_used_at, days_unused}``;
3. a diff report appended to ``knowledge/changelog.md`` — added,
   changed and retired playbook entries for this run, with the run
   timestamp.

Flags:

* ``--since 7d`` — restrict clustering to base records newer than the
  given window;
* ``--min-support 3`` — minimum cluster support required to emit a
  playbook;
* ``--dry-run`` — compute the clusters and print the top-20 table
  without writing ``playbooks.md``, ``stale.json`` or the changelog
  diff.

Exit status: the command exits non-zero if the distill job produced zero
new playbooks for 14 consecutive days, signalling that the capture loop
has gone quiet.

``kb distill`` — bootstrap from execution history
-------------------------------------------------

``kb distill [--days 30] [--min-support 3] [--apply]``

Bootstraps the empty knowledge base from execution history.

Pipeline:

1. read ``metrics/task_log.jsonl`` for the window (default ``--days 30``);
2. group tasks by ``task_type`` and by normalized tool-call sequence
   signature;
3. for each group with support ``>= --min-support`` (default 3) emit a
   candidate entry:

   ``{id, kind: 'pattern'|'pitfall'|'procedure', claim, evidence: [task_ids], support_count, first_seen, last_seen, confidence}``;

4. for groups whose ``retry_rate`` or p95 latency exceeds 1.5x the
   global median, emit a ``pitfall`` candidate instead;
5. write candidates to ``knowledge/inbox.jsonl`` and print a summary
   table.

With ``--apply``, promote inbox entries into
``knowledge/entries/<kind>/<id>.md`` and move the inbox rows to
``knowledge/inbox_archive.jsonl``.

Flags:

* ``--days 30`` — window of execution history to mine;
* ``--min-support``

``kb distill`` — per-task-type playbooks
----------------------------------------

``kb distill [--min-count 3] [--window 7d]``

New CLI command that distills recurring execution patterns into
per-task-type playbooks.

Behavior:

1. read ``knowledge/base.jsonl``;
2. restrict the input to entries inside the ``--window`` (default
   ``7d``);
3. group the remaining entries by ``task_type``;
4. for each group with ``>= --min-count`` occurrences (default 3), emit
   a markdown playbook to ``knowledge/playbooks/<task_type>.md``
   containing:

   * the most common tool-call sequence for that task type;
   * the median duration across the group's runs;
   * the median token cost across the group's runs;
   * the parameter values that appeared in more than 80% of the runs.

5. print a summary of the playbooks written (task type, occurrence
   count, output path).

Flags:

* ``--min-count 3`` — minimum number of occurrences a task-type group
  must have before a playbook is emitted;
* ``--window 7d`` — window of base records to consider when grouping;
* ``--dry-run`` — preview: compute the groups and print the playbook
  contents (or the summary table) without writing anything to
  ``knowledge/playbooks/``.

Registration: the command is registered in the main argparse/typer
entrypoint (``src/cli/__main__.py``) alongside the existing commands.