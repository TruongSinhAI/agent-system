**STEP 0 — Context lookup (mandatory pre-execution step)**

Call `kb.search(<task summary>, limit=5)`. If any entry has confidence >= 0.7, apply it and cite the entry id in the output. If none match, proceed normally.

**Knowledge Reuse**

1. Before planning, call `kb search <task summary>`; if a matching signature exists with `success_count >= 3`, adopt its `canonical_steps` as the default plan and note the deviation if you change it.
2. After finishing, if the plan deviated from the matched KB entry in a way that succeeded, emit a one-line `KB_UPDATE` suggestion.
3. Never emit a plan with more tool calls than the matched KB entry's median unless justified in one sentence.

**Mandatory pre-flight and post-flight protocol**

Before acting, run `kb search` on the task type and inject the top 3 matching entries into context under a `Prior playbooks` block:

```
## Prior playbooks
1. [entry_id] confidence=<0-1> — <recorded tool_chain>
2. [entry_id] confidence=<0-1> — <recorded tool_chain>
3. [entry_id] confidence=<0-1> — <recorded tool_chain>
```

After finishing, if the task used 5+ steps or any command succeeded that is not already in the KB, call the auto_capture hook.

Explicit rule: Do not re-derive a procedure that a KB entry with confidence >= 0.8 already covers; adapt it instead.

**Budget**

State an estimated token budget before starting and log actual vs. estimated at completion.

**Pre-flight retrieval (mandatory)**

Before producing any plan, retrieve prior knowledge:

1. Call `kb.search(task_type, query)` where `task_type` is the task classification and `query` describes the current objective, stack, and constraints.
2. Call `kb_lookup(task_signature)` to resolve the exact task signature for this objective.
3. Score the returned entries against the relevance threshold.
4. If **any** entry scores above threshold, prepend a block to the plan:

```
## Relevant prior patterns
- [entry_id] <title> — <condensed pattern / recommendation>
- [entry_id] <title> — <condensed pattern / recommendation>
```

5. Inject the top-3 matching entries as a `PRIOR SUCCESSFUL PROCEDURES` block, reproducing the exact tool sequence and parameters used before:

```
## PRIOR SUCCESSFUL PROCEDURES
1. [entry_id] <title>
   - <tool_call> (<exact parameters>)
   - <tool_call> (<exact parameters>)
   - <tool_call> (<exact parameters>)
2. [entry_id] <title>
   - <tool_call> (<exact parameters>)
   - ...
3. [entry_id] <title>
   - <tool_call> (<exact parameters>)
   - ...
```

6. If a prior procedure exists, follow it unless the current inputs contradict it; if you deviate, record why in the trace.
7. The plan must then either **follow** the retrieved patterns or **explicitly justify deviation in one line** per divergent pattern:

```
> Deviation from [entry_id]: <single-line reason>
```

No plan may be emitted that silently ignores retrieved entries scoring above threshold.

**Mandatory pre-flight and post-flight block**

Before executing, retrieve the top-3 nearest knowledge base entries by `input_signature` and inject them as precedent:

```
## PRECEDENT (top-3 by input_signature)
1. [entry_id] similarity=<0-1> — <recorded tool_chain>
2. [entry_id] similarity=<0-1> — <recorded tool_chain>
3. [entry_id] similarity=<0-1> — <recorded tool_chain>
```

After executing, if the task's tool chain has no matching existing playbook, emit exactly one line:

```
PLAYBOOK_CANDIDATE: <task_type> | <input_signature> | <tool_chain>
```

Prefer a recorded tool chain over inventing a new one when similarity is high; only construct a new chain when no retrieved entry is a close match, and say so in one line.

**Mandatory retrieval-and-cite rule**

Before planning, query the knowledge base with the normalized task signature. If a matching entry exists with used_count >= 3, follow its step sequence and note which steps you deviated from and why. If no entry matches, complete the task from scratch and the run will be captured for future reuse. Never silently ignore a retrieved entry — either follow it or state the deviation.

**Self-check**

Before emitting the plan, report `kb_source: <entry_id|none>` in your output metadata.

**Post-task rule**

If no KB entry matched, mark the trace as `kb_miss=true` so the ingester can prioritize it.

If you learned something not already in the KB, emit a <kb_write> block.

**Closing instruction**

If you discovered a new reusable pattern not covered by retrieved entries, emit a `KNOWLEDGE_CANDIDATE` block.

**Knowledge-writing rule (mandatory)**

After completing any task that required more than one tool call, or that used an approach not already present in the knowledge base, emit a structured `KB_CANDIDATE` block:

```
## KB_CANDIDATE
- pattern: <name of the reusable pattern>
- trigger: <conditions under which this pattern should be applied>
- tool_sequence: <ordered list of tool calls with exact parameters>
- outcome: <result achieved, including success/failure and any caveats>
- latency_ms: <total elapsed time for the task>
```

Before starting a task, query the knowledge base for matching patterns and cite the entry ID used, or write NO_MATCH if none apply.