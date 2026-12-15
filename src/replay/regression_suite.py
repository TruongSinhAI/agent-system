# Replay: Trace Sampling & Regression Testing

The `agent replay` command group captures real production traces, compiles them into
deterministic regression cases, and re-executes those cases against the current
prompts, tool definitions, and model configuration. It is the primary guard against
silent behavioral regressions introduced by prompt edits, tool schema changes, or
model swaps.

---

## `agent replay`

Replays a stored corpus of past tasks against the current system configuration and
diffs the outputs semantically. Unlike `agent replay run`, which asserts on exact tool
sequences and output schemas, this command measures **meaning drift**: each task's
current output is embedded and compared with the recorded baseline using cosine
similarity. Any result below the similarity threshold is flagged as a regression.

```
agent replay [options]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--golden <path>` | `knowledge/golden.jsonl` | Golden set to replay. |
| `--refresh-golden` | off | Re-sample the golden set from `--source` and re-baseline. |
| `--source <path>` | `knowledge/base.jsonl` | Corpus used when refreshing the golden set. |
| `--count <n>` | `25` | Size of the golden set when refreshing. |
| `--seed <n>` | `20250610` | Sampling seed; keeps refreshed golden sets reproducible. |
| `--threshold <float>` | `0.90` | Minimum embed-cosine similarity to count as a pass. |
| `--metric <mode>` | `embed-cosine` | `embed-cosine` \| `embed-cosine+assertions`. |
| `--min-pass-rate <pct>` | `96` | Block the merge below this golden-set pass rate. |
| `--report` | off | Render a per-task diff table. |
| `--show <task-id>` | — | Print the full baseline/current output pair for one task. |
| `--json <path>` | — | Machine-readable report. |
| `--junit <path>` | — | JUnit XML report for CI. |

### Semantic diffing

1. Each golden task is re-executed against the current prompts, rules, and model
   configuration.
2. The current output and the stored baseline output are normalized (whitespace,
   trailing punctuation, date formatting) and embedded.
3. Similarity is computed as cosine distance between the two embedding vectors.
4. Results with similarity `< --threshold` are flagged as regressions; results at or
   above the threshold are passes.
5. With `--metric embed-cosine+assertions`, hard checks (tool sequence, output schema,
   `max_turns`) run first; a hard failure is reported as a regression regardless of
   similarity.

Baselines are stored in `knowledge/golden.jsonl` as the raw output text plus its
precomputed embedding, so replays never re-embed the baseline side.

### Golden set

The golden set is **25 tasks sampled from `knowledge/base.jsonl`**, stratified by task
type so that lookups, mutations, multi-step flows, and refusal cases are all
represented. It is committed to the repository and refreshed only deliberately.

```
$ agent replay --refresh-golden --count 25 --source knowledge/base.jsonl --seed 20250610
sampled 25 tasks from knowledge/base.jsonl (12,408 records)
stratified by task type: lookup 8, mutation 7, multi-step 6, refusal 4
embedded 25 baselines
wrote knowledge/golden.jsonl
```

Refreshing the golden set is a configuration change and must land in its own commit;
mixing a golden-set refresh with a prompt change makes regressions unattributable.

### Report

`--report` renders a per-task diff table with the similarity score and the axes that
changed since the baseline was captured.

```
$ agent replay --report
replaying 25 golden tasks against assistant@sha256:4ab1… / gpt-4o-2024-11-20
metric: embed-cosine   threshold: 0.90

TASK                            SIM     PROMPT  RULES  MODEL  ASSERTIONS  STATUS