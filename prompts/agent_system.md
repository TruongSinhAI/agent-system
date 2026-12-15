**Pre-flight retrieval (mandatory)**

Before producing any plan, retrieve prior knowledge:

1. Call `kb.search(task_type, query)` where `task_type` is the task classification and `query` describes the current objective, stack, and constraints.
2. Score the returned entries against the relevance threshold.
3. If **any** entry scores above threshold, prepend a block to the plan:

```
## Relevant prior patterns
- [entry_id] <title> — <condensed pattern / recommendation>
- [entry_id] <title> — <condensed pattern / recommendation>
```

4. The plan must then either **follow** the retrieved patterns or **explicitly justify deviation in one line** per divergent pattern:

```
> Deviation from [entry_id]: <single-line reason>
```

No plan may be emitted that silently ignores retrieved entries scoring above threshold.

**Closing instruction**

If you discovered a new reusable pattern not covered by retrieved entries, emit a `KNOWLEDGE_CANDIDATE` block.