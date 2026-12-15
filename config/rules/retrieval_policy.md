# Knowledge Base Operating Rules

## 1. Retrieval Gate (pre-execution)

Before executing **any** task, the agent must perform a retrieval lookup against the knowledge base:

1. **Query** the knowledge base using the task's `task_signature` for similarity matching.
2. **Evaluate** the top-1 result:
   - **If top-1 similarity >= 0.85:**
     - Inject the matched entry's `approach` into the prompt for the task.
     - Log the task as `kb_assisted`.
   - **If there is no match, or top-1 similarity < 0.85:**
     - Proceed without injection.
     - Log the task as `kb_miss`.
     - Tag the entry written on task completion with `gap: true`.

## 2. Entry Authoring (on completion)

- Every entry written on task completion records its originating task's gate outcome.
- Entries produced from a `kb_miss` task must carry the tag `gap: true`.

## 3. Weekly Documentation Review

- Once per week, aggregate all entries tagged `gap: true`.
- Group them by `task_signature` and rank by frequency.
- **Surface the top 5 recurring `gap: true` signatures** as candidates for manual documentation.
- Each surfaced candidate should include:
  - The `task_signature`
  - Occurrence count
  - Representative task instances
- Manual documentation of a promoted candidate produces a new knowledge base entry, retiring that gap signature from future weekly surfaces.