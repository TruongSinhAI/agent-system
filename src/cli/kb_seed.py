# `kb-seed` — Bootstrap a Knowledge Base by Clustering the Task Ledger

## Summary

Adds a new CLI command that populates an empty knowledge base from work already
recorded in the task ledger, so operators do not have to author entries by hand at
onboarding time. The command scans the ledger, clusters tasks by embedding
similarity of their prompt+result payload, and writes one KB entry per cluster
containing the canonical prompt, the tool call sequence, and the observed median
latency.

```
kb-seed [--days 7] [--min-use 3] [--dry-run] [--apply]
kb-seed --report
```

`kb-seed` never commits on its own: it prints a reviewable table of cluster size,
representative task, and proposed entry, and requires `--apply` to write the KB
entries. `--dry-run` emits a preview file and commits nothing.

`kb-seed --report` lists the clusters that are still singletons — tasks that did
not co-cluster with anything else — as candidate features or coverage gaps.

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `--days <n>` | `7` | How far back to reach into the task ledger. Accepts `Nd` (days), `Nh` (hours), or `Nm` (months). |
| `--min-use <n>` | `3` | Minimum cluster size before a cluster is promoted to a KB entry. Clusters below the threshold are reported as `low-support` and dropped from the proposed table. |
| `--dry-run` | off | Scan, embed, cluster, and emit a JSONL preview of the proposed entries. Writes nothing to the knowledge base. |
| `--apply` | off | Commit the proposed entries. Required to write; without `--apply` or `--dry-run` the command prints the table and exits without writing. |
| `--report` | off | Print singleton clusters only: tasks whose nearest neighbour is outside the similarity threshold, i.e. patterns seen exactly once. |

## How clustering works

The run proceeds in five steps:

1. **Stream the ledger.** Records are read as a forward-only stream within the
   `--days` window so that arbitrarily large ledgers never have to be held in memory.
2. **Embed each task.** The prompt and result payload of each record are concatenated
   and embedded; the resulting vector is the task's cluster key.
3. **Cluster by similarity.** Vectors are grouped by embedding similarity; a task
   joins an existing cluster when its similarity to the cluster's centroid exceeds
   the threshold, otherwise it starts a new cluster.
4. **Reduce each cluster.** For every cluster the command computes the canonical
   prompt (the medoid record's prompt, which minimises total distance to the rest of
   the cluster), the modal ordered tool call sequence, the observed median latency,
   and the cluster size.
5. **Propose.** Any cluster with size `>= --min-use` is emitted as a proposed KB
   entry. Clusters below the threshold are reported as `low-support` and dropped.

Each proposed entry contains:

- `canonical_prompt` — the medoid prompt for the cluster;
- `tool_sequence` — the modal ordered list of tool names invoked across the cluster;
- `median_latency` — observed median latency across matching tasks;
- `cluster_size` — number of ledger records in the group;
- `representative_task` — the task id of the medoid record;
- `example_task_ids` — up to 5 further representative task ids from the cluster.

## Output table and audit file

Each run prints a table with one row per proposed cluster: cluster size,
representative task, and the proposed entry (canonical prompt, tool sequence,
median latency). `low-support` clusters are listed separately with their counts.

An audit file is written at `logs/kb_seed_audit.json` recording the window, the
similarity threshold, per-cluster sizes and centroids, proposed entry paths, the
singleton list, and whether the run was a dry run or was applied.

## Applying and re-running

`--apply` writes the proposed entries to the knowledge base, one file per cluster,
named from the cluster's dominant tool and a short hash of the centroid. Re-running
`kb-seed --apply` is idempotent: clusters whose centroid already maps to an existing
entry update the canonical prompt, tool sequence, median latency, and cluster size
in place rather than duplicating the entry.

## Singleton report

`kb-seed --report` prints the clusters of size 1 — tasks whose prompt+result had no
neighbour within the similarity threshold inside the window. These are surfaced as
candidate features or gaps: a singleton that recurs in a later window is a pattern
worth promoting, and a singleton that never recurs is either a one-off or a hole in
the knowledge base. The report is read-only and never writes entries.