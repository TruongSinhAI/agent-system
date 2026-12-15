# Task Planning Protocol — Retrieval-Augmented Execution

## 0. Mandatory Pre-Flight Retrieval (must run before any planning)

Before producing a plan, the agent MUST complete the following sequence:

1. **Embed the incoming task description.** Take the raw task text as submitted by the user (verbatim, unmodified) and produce an embedding vector for it. Do not summarize, normalize, or paraphrase the task before embedding.
2. **Query the knowledge base for nearest signatures.** Issue a similarity search against the pattern store with `top_k = 3`, returning the three nearest stored signatures by embedding distance.
3. **Inject a context block titled `PRIOR SUCCESSFUL PATTERNS`.** The block MUST contain, for each of the three retrieved patterns:
   - `steps_json` — the pattern's recorded step sequence, verbatim
   - `success_count` — the number of confirmed successful executions of that pattern

   Format:

   ```
   ### PRIOR SUCCESSFUL PATTERNS

   **Pattern 1**
   - hash: <signature_hash>
   - steps_json: <steps_json>
   - success_count: <success_count>

   **Pattern 2**
   - hash: <signature_hash>
   - steps_json: <steps_json>
   - success_count: <success_count>

   **Pattern 3**
   - hash: <signature_hash>
   - steps_json: <steps_json>
   - success_count: <success_count>
   ```

## 1. Reuse Decision Rule (explicit)

**If a prior pattern matches with `success_count >= 3`, follow it and state which pattern you reused; otherwise plan from scratch and flag the task as novel.**

Concretely:

- Scan the three retrieved patterns in rank order.
- If **any** pattern has `success_count >= 3` and is judged a genuine match for the current task, adopt that pattern's `steps_json` as the execution plan.
- The plan output MUST name the reused pattern by its `hash` (e.g., "Reusing pattern `a3f19c` …").
- If no pattern meets the threshold, or none is a genuine match, ignore the retrieved `steps_json`, plan from scratch, and explicitly flag the task as **novel**.

## 2. Post-Task Reporting (mandatory)

After completing the task, the agent MUST emit a single trailing line recording reuse provenance so that reuse rate is measurable:

```
reused_pattern: <hash|none>
```

- `<hash>` — the signature hash of the pattern that was actually reused, if any.
- `none` — emitted whenever the task was planned from scratch or flagged as novel.

This field must appear exactly once, as the final line of the response, and must never be omitted.