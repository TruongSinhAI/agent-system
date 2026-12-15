`kb distill` — mine recent task-execution traces into reusable procedures.

`kb distill` reads the tail of the task-execution trace log, clusters task
records by *prompt signature* (the normalised user prompt) plus the ordered
tool-call sequence used to satisfy it, and surfaces every cluster that recurs
at least ``--min-count`` times (default: 3) as a candidate reusable procedure.

Each candidate is rendered as a draft knowledge-base entry carrying:

* a title derived from the dominant prompt/task type,
* a trigger condition (prompt signature + tool fingerprint + example prompts),
* an ordered step list reconstructed from the successful tool sequence,
* provenance links back to every source ``task_id`` in the cluster.

Drafts are emitted as JSON under ``knowledge_base/candidates/``.  Nothing is
promoted into the live KB (``knowledge_base/entries.json``) unless ``--apply``
is passed; ``--dry-run`` previews the run without writing anything.

    kb distill [--window 7d] [--min-count 3] [--dry-run]
    kb distill --apply [--window 30d] [--min-count 5]
    kb distill --prune [--prune-window 30d]

Every mining run prints a table of
``cluster_id | occurrences | avg_tokens | avg_latency | proposed_entry`` and
persists a ``distilled_at`` watermark so later runs only look at new traces.
``kb distill --prune`` separately flags live KB entries that recorded zero
retrieval hits over the last 30 days.

``kb distill`` — CLI command
----------------------------

``kb distill`` is the command-line entry point for mining the knowledge base.
It reads ``knowledge/base.jsonl``, clusters entries by *normalized
``input_signature``* — the hash of ``task_type`` plus the sorted list of
top-level argument keys — and, for every cluster with at least ``--min-cluster``
members (default: 5), writes a new entry back into ``knowledge/base.jsonl`` of
type ``recipe``.

Each emitted recipe carries:

* the **median tool chain** for the cluster (the per-position median of the
  ordered tool-call sequences, so a single outlier call does not shift the
  recipe),
* the **median duration** across cluster members,
* the **most common argument shape** (the modal set of argument keys, types and
  default-presence flags observed in the cluster).

Flags:

* ``--min-cluster N`` — minimum cluster size before a recipe is promoted
  (default: 5).
* ``--dry-run`` — compute and print the clusters and recipes without writing
  anything to ``knowledge/base.jsonl``.
* ``--prune-stale 30d`` — drop recipes that have recorded no retrieval hits in
  the last 30 days.

The run prints a summary table of clusters **promoted**, **merged** (folded into
an existing recipe with the same signature), and **pruned**.

    kb distill [--min-cluster 5] [--dry-run] [--prune-stale 30d]

``kb distill`` — playbook emitter
---------------------------------

``kb distill [--min-occurrences 5] [--out playbooks/]`` loads the KB entries,
clusters them by *task_signature family* — ``task_type`` plus an
**overlapping** ``tool_chain`` (two entries land in the same family when their
tool chains share a contiguous subsequence, not merely when they are equal) —
and, for every family whose membership is at least ``--min-occurrences``
(default: 5), emits one Markdown playbook file into ``--out`` (default
``playbooks/``).

Each playbook carries:

* the **canonical task signature** for the family,
* the **most common tool chain** (the modal ordered sequence across members),
* **median and p95 duration** across the cluster's observed runs,
* the **observed input schema** (argument keys, types and default-presence
  flags, widened to the union of member shapes),
* a **generated reusable prompt fragment** derived from the family's dominant
  phrasing.

The run also emits ``playbooks/index.json`` mapping ``task_type`` -> playbook
path, and prints a table of the **top 10 clusters by volume**.

``--dry-run`` inspects the run — clusters, playbooks and index — without
writing to ``--out``.  The emitter is wired into a nightly cron so playbooks
track the KB without a manual step.

    kb distill [--min-occurrences 5] [--out playbooks/] [--dry-run]

``kb-distill`` — playbook emitter
---------------------------------

``kb-distill`` is the batch/automation entry point.  It loads task records,
clusters them by *prompt-hash similarity* and task class using TF-IDF over the
normalised prompts, and — for every cluster whose support is at least
``--min-support`` and whose success rate is at least ``--min-success`` — emits a
Markdown playbook into ``--out`` (default ``knowledge/base/playbooks/``).

Each playbook carries YAML front-matter (``support``, ``success_rate``,
``last_validated``, ``source_task_ids``) followed by the canonical prompt
template, the observed best-performing parameter set, the