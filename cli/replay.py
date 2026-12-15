# System Commands

## `system replay`

Builds and runs the golden regression suite.

### Behaviour

1. **Selection.** Picks the N=100 highest-confidence verified tasks, stratified across intent types so that no single intent type dominates the sample. Stratification weights are derived from the live intent-type distribution of verified tasks; each stratum is filled round-robin by descending confidence, and the remainder is topped up from the global confidence ranking. Selection is deterministic for a given task store (tie-broken by task id).
2. **Snapshot.** Writes one file per case to `tests/golden/cases/*.json`, capturing the task inputs and the expected outputs:

   ```json
   {
     "id": "<task-id>",
     "intent_type": "<intent>",
     "confidence": 0.97,
     "inputs": { "...": "..." },
     "expected": { "output": "...", "artifacts": [], "status": "ok" },
     "version": { "prompt": "<prompt-sha>", "rules": "<rules-sha>", "tools": "<tools-sha>" }
   }
   ```
3. **Replay.** Re-executes every case against the current prompt/rule/tool version in a sandbox (no network, no side effects, filesystem writes redirected to a scratch dir, tool calls stubbed or executed in dry-run mode).
4. **Exit code.** Non-zero on any divergence. Prints a per-case diff:

   ```
   FAIL  tests/golden/cases/0042.json  (intent: booking, confidence 0.98)
   - expected: status=ok
   + actual:   status=error(tool_timeout)
   - expected output: "Confirmed for 3 guests."
   + actual output:   ""
   ```

   Summary line: `100 cases, 97 passed, 3 diverged`.

### Flags

- `--baseline` — re-snapshot instead of replay. Overwrites `tests/golden/cases/*.json` with the current behaviour after an intentional behaviour change. Prints the count of changed cases so the diff can be reviewed before commit.
- `-n, --count <N>` — override the sample size (default `100`).
- `--filter <intent-type>` — restrict to one or more intent strata.
- `--json` — emit machine-readable results on stdout.

### CI

Runs on every rule or prompt edit. Triggered by changes to any of:

- `prompts/**`
- `rules/**`
- `tools/**`

The CI step is `system replay` (not `--baseline`), so an unreviewed behaviour change fails the build. `--baseline` is a local, deliberate action and its resulting `tests/golden/cases/*.json` changes must appear in the same commit as the prompt/rule/tool edit.