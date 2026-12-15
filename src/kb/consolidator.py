# Knowledge Consolidation Job

## Job definition

```
agent kb consolidate --window=7d
```

Weekly consolidation pass over the knowledge store. Runs once per week, scoped to a rolling 7-day window of task records and the entries they produced.

## Clustering

Entries are clustered by `task_type`. Clustering is exact-match on `task_type`; no fuzzy or semantic merging is performed at this stage.

## Promotion

A pattern appearing in **>= 5 similar tasks** within the window is promoted into a distilled `playbook` entry.

Each promoted playbook entry carries:

- `usage_counter` — incremented on every retrieval that selects the entry
- `success_delta` — signed change in task success attributable to the entry, accumulated across uses

Promoted entries are written to `knowledge/playbooks.jsonl`.

## Demotion

Entries unused for **30 days** are demoted. Demoted entries are retained but excluded from default retrieval unless explicitly requested.

## Retriever weighting

The retriever prefers playbook entries over raw entries at **2x weight**. A playbook entry and a raw entry with equal relevance score resolve in favour of the playbook entry.

## Logging

Each weekly run logs a diff containing:

- playbook count (before → after)
- promotion rate (promoted patterns / clustered patterns)
- mean retrieval-hit rate across the window