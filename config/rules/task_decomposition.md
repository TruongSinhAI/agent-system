If a task's expected tool-call count exceeds 6, or its estimated duration exceeds 120s, split it into subtasks and execute them sequentially. Record each subtask as its own trace entry.

Hard cap: 8 subtasks per parent task. The parent task aggregates the subtask results into a single parent trace entry.

Worked example:

Parent task: "Audit the payments service for unused feature flags."
Estimate: 9 tool calls, ~150s. Both thresholds are exceeded, so split.

Subtasks (executed sequentially, each its own trace entry):
1. List all flag definitions in the service. (2 calls, ~15s)
2. Grep call sites for flags 1-5. (2 calls, ~20s)
3. Grep call sites for flags 6-10. (2 calls, ~20s)
4. Cross-reference flags with config overrides. (1 call, ~10s)
5. Summarize flags with zero call sites. (1 call, ~10s)

Total: 8 tool calls across 5 subtasks, under the 8-subtask cap. Each subtask writes its own trace entry with its inputs, tool calls, and output. The parent entry then aggregates: it lists the 5 subtask entries, reports the combined result (3 unused flags), and closes the parent task.

If a split would require more than 8 subtasks, group the remaining work into the final subtask rather than exceeding the cap.