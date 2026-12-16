`kb distill` — per-task-type playbooks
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

``kb distill`` — nightly pattern, outlier and contradiction distillation
-----------------------------------------------------------------------

``kb distill [--days 7] [--min-support 3] [--dry-run]``

Registered as a subcommand in ``src/cli/__main__.py`` alongside the
existing commands and scheduled to run nightly via cron:

    0 3 * * *  cd /srv/kb && kb distill --days 7 --min-support 3

Reads ``knowledge/base.jsonl``, restricts the input to records inside
the ``--days`` window (default ``7``) and groups them by ``task_type``.
For each group it derives three artifacts:

1. ``knowledge/patterns.md`` — for every task type, the top-3 fastest
   and cheapest execution paths (by duration and by token cost), each
   listed with its tool sequence, duration, token cost and occurrence
   count; a pattern is promoted only when it has been seen at least
   ``--min-support`` times (default 3);
2. ``knowledge/outliers.md`` — every task whose duration exceeds 2x the
   p90 duration or whose token cost exceeds 2x the p90 token cost, each
   with the offending metric, the threshold it crossed and a raw trace
   link to the underlying trace file;
3. ``knowledge/contradictions.md`` — pairs of records sharing the same
   ``prompt_hash`` but carrying divergent plans (different tool
   sequences or different parameter values), listed with both task ids,
   the shared prompt hash and a diff of the two plans.

Flags:

* ``--days 7`` — window of base records to consider when grouping;
* ``--min-support 3`` — minimum number of occurrences a pattern must
  have before it is promoted into ``patterns.md``;
* ``--dry-run`` — compute the groups, the outliers and the
  contradictions and print the summary table without writing
  ``patterns.md``, ``outliers.md`` or ``contradictions.md``.

Exit status: the command exits non-zero and prints a summary table
(task type, patterns promoted, outliers flagged, contradictions found,
output paths) whenever ``knowledge/patterns.md`` changes as a result of
the run, so that the nightly job surfaces new recurring patterns.

``kb distill`` — clustered playbook candidates and ``kb stats``
---------------------------------------------------------------

``kb distill [--window 7d] [--min-count 3] [--apply]``

New CLI command that clusters stored success traces by
``task_signature`` and, for any cluster with ``>= --min-count``
occurrences (default 3), emits a candidate playbook entry containing:

* a canonical step sequence for the cluster;
* the tool order that succeeded most often in that cluster;
* the median duration across the cluster's runs;
* the median token cost across the cluster's runs.

Behavior:

1. read the stored success traces from ``knowledge/base.jsonl``;
2. restrict the input to records inside the ``--window`` (default
   ``7d``);
3. cluster the remaining records by ``task_signature``;
4. for every cluster with ``>= --min-count`` occurrences, build the
   candidate playbook entry described above;
5. write the candidates to ``knowledge/playbooks.md`` and print a diff
   of the file for human approval;
6. with ``--apply``, commit the printed candidates into
   ``knowledge/playbooks.md`` instead of only proposing them.

Flags:

* ``--window 7d`` — window of stored traces to consider when
  clustering;
* ``--min-support 3`` — minimum number of occurrences a cluster must have
  before a candidate playbook entry is emitted;
* ``--apply`` — commit the proposed playbook entries to
  ``knowledge/playbooks.md``.

``kb stats`` — knowledge-base statistics
----------------------------------------

``kb stats``

Reports, for the current knowledge base:

* the entry count in ``knowledge/base.jsonl``;
* the hit rate (entries retrieved and used over entries retrieved);
* the top playbooks, ranked by occurrence count.

``kb-distill`` — n-gram clustered playbooks with staging
--------------------------------------------------------

``kb-distill [--since 7d] [--min-support 5] [--dry-run] [--report]``

New CLI command that reads the captured success traces, clusters them by
``task_type`` + tool-sequence n-gram, and emits markdown playbook
entries into ``knowledge/playbooks/<task_type>.md``.

Behavior:

1. read the captured success traces;
2. restrict the input to records at or after ``--since`` (default
   ``7d``);
3. cluster the remaining records by ``task_type`` combined with the
   tool-sequence n-gram, so that clusters share both a task type and a
   tool order;
4. for every cluster, emit a markdown playbook entry into
   ``knowledge/playbooks/<task_type>.md`` with the following sections:

   * **Trigger** — the intent patterns observed for the cluster;
   * **Procedure** — the canonical tool sequence for the cluster;
   * **Observed params** — median and percentiles for the parameters
     seen in the cluster's runs;
   * **Support count** — the number of runs backing the cluster.

5. entries whose support is below ``--min-support`` (default 5) are not
   promoted; they are written to the ``candidates/`` staging folder
   (``knowledge/playbooks/candidates/<task_type>.md``) for review;
6. print a summary of the entries promoted and the entries staged.

Flags:

* ``--since 7d`` — window of captured traces to consider when
  clustering;
* ``--min-support 5`` — minimum support a cluster must have before its
  entry is promoted into ``knowledge/playbooks/<task_type>.md``;
* ``--dry-run`` — compute the clusters and print the playbook entries
  and the summary without writing to ``knowledge/playbooks/`` or
  ``knowledge/playbooks/candidates/``.

``kb-distill --report`` — cluster coverage report
-------------------------------------------------

``kb-distill --report``

Prints, for the current set of captured traces:

* the cluster count;
* the coverage %, i.e. the share of traces that fall into a cluster;
* the top un-clustered intents, ranked by occurrence count.