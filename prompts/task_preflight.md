## Pre-Flight Retrieval (mandatory)

Before any planning occurs, the agent must retrieve prior experience from the knowledge store.

1. **Query.** Call `KnowledgeStore.query(task_signature, k=3)`. This call is not optional and must complete before the planner is invoked.

2. **Inject.** Each returned match is injected into the planner context as a single line:

   ```
   PRIOR SUCCESSFUL RUNS: <signature> | tools: <list> | duration: <ms> | used_count: <n>
   ```

   All three matches are injected in descending `used_count` order.

3. **Reuse rule.** The planner must reuse the tool sequence of the match with the highest `used_count`, unless the task explicitly diverges from it (a different input modality, a different target artifact, or a stated constraint that the prior sequence cannot satisfy). Divergence must be justified in the plan, not silently applied.

4. **Attribution.** Every execution record must append `kb_hits: [ids]` listing the ids of the injected matches, so that entry usefulness is attributable across runs.

5. **Zero hits.** If `KnowledgeStore.query` returns nothing, the record must still carry `kb_hits: []`. An empty list is emitted explicitly rather than omitted, so cold-start tasks (no prior experience exists) are distinguishable from retrieval misses (prior experience exists but was not retrieved).