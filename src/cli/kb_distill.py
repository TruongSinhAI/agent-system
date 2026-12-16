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

``kb stats``
------------

``kb stats`` prints, from the same module:

* total entry count in ``knowledge/patterns.jsonl``;
* the top 10 task types by volume;
* playbook coverage percentage (task types with a playbook in
  ``knowledge/playbooks/`` over task types with at least one entry).

Registration
------------

``distill``, ``promote``, ``reject`` and ``stats`` are registered in the
main CLI entrypoint alongside the existing commands.