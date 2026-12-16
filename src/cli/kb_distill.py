`kb distill` — tool-sequence playbook distillation and `kb stats`
-----------------------------------------------------------------

``kb distill --since 7d --min-count 3 --out knowledge/base.jsonl``

New CLI command that reads the run log, groups tasks by their
``tool_sequence`` signature, keeps only the clusters with
``>= --min-count`` occurrences (default 3) and a 100% success rate, and
emits a markdown-ish playbook entry for each surviving cluster.

Behavior:

1. read the run log;
2. restrict the input to records at or after ``--since`` (default
   ``7d``);
3. group the remaining records by ``tool_sequence`` signature;
4. keep only clusters with ``>= --min-count`` occurrences (default 3)
   and a 100% success rate across the cluster;
5. emit a markdown-ish playbook entry per surviving cluster containing:

   * **Goal** — the task intent shared by the cluster;
   * **Required tools** — the tools every run in the cluster used;
   * **Ordered steps** — the canonical tool sequence, in order;
   * **Common params** — the parameter values seen in the majority of
     the cluster's runs;
   * **Anti-patterns** — the tool orders and parameter values that
     preceded a failure in the same task family;

6. write the entries to ``--out`` (default ``knowledge/base.jsonl``).

Flags:

* ``--since 7d`` — window of run-log records to consider when grouping;
* ``--min-count 3`` — minimum number of occurrences a cluster must have
  before a playbook entry is emitted;
* ``--out knowledge/base.jsonl`` — destination of the emitted playbook
  entries.

``kb stats`` — knowledge-base statistics
----------------------------------------

``kb stats``

Reports, for the current knowledge base:

* the entry count;
* the coverage %, i.e. the share of today's tasks matched by an entry;
* the stale entries, i.e. entries unused for more than 30 days.

Scheduling: ``kb stats`` is wired into the daily job so that the
coverage % is recorded over time and tracked as a trend.