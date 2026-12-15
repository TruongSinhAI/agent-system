# Synthesizer Agent (Nightly)

A nightly maintenance agent that distills recent knowledge base entries into reusable patterns and candidate improvements. It never mutates live prompts or automations directly; every action it takes is a proposal awaiting human approval.

## Schedule

- **Runs:** nightly at `02:30` local time.
- **Window:** knowledge base entries created or materially updated in the **last 24 hours** (rolling window, inclusive of `now - 24h`).
- **Missed runs:** on wake, the agent catches up using the latest successful run timestamp; if more than 72h have elapsed, it processes only the most recent 24h and logs a `window_gap` warning rather than reprocessing history.

## Pipeline

### 1. Ingest

Read all knowledge base entries whose `updated_at` falls inside the window. Skip entries marked `private: true` or `exclude_from_synthesis: true`.

### 2. Cluster by task-type hash

For each entry, compute a stable task-type hash from normalized fields:

```
task_type_hash = sha1(
  normalize(intent) + "|" +
  normalize(tool_sequence) + "|" +
  normalize(domain)
)
```

- `normalize()` lowercases, strips punctuation, collapses whitespace, and removes identifiers (UUIDs, timestamps, paths, numeric IDs).
- `tool_sequence` is the ordered list of tool/action names only, with arguments dropped.
- Entries with no resolvable `intent` are assigned hash `unknown` and reported separately, never clustered.

Clusters with a single member are retained but flagged `singleton: true` and excluded from frequency ranking.

### 3. Score

For each cluster compute:

- `frequency` — entry count in window
- `success_rate` — share of entries marked `outcome: success`
- `avg_steps` — mean action count
- `recency` — weighted mean of `1 / age_days`

Rank clusters by `frequency * success_rate`, descending.

### 4. Write outputs

## Output 1 — `knowledge/SYNTHESIS.md`

Rewritten in full on each run (idempotent, not appended).

```markdown
# Synthesis — {date}

Window: {window_start} → {window_end}
Entries analyzed: {n} · Clusters: {c} · Singletons: {s}

## Top task patterns

### 1. {cluster_label}
- Hash: `{task_type_hash}`
- Frequency: {frequency} ({pct}% of window)
- Success rate: {success_rate}
- Avg steps: {avg_steps}

**Successful procedure**
{ordered steps extracted from the highest-scoring successful entry in the cluster}

**Variations observed**
{notable deviations across the cluster}

**Open questions**
{conflicts between entries, or steps that only appear in failed runs}

## Unclassified
{count and one-line description of entries hashed to `unknown`}
```

The "successful procedure" for each cluster is taken from the entry with the fewest steps among those marked `outcome: success`; ties break on most recent.

## Output 2 — `proposals/`

One file per ranked candidate, written to `proposals/YYYY-MM-DD-{slug}.md`. Candidates are generated in this priority order:

1. **Reusable prompt template** — a cluster with `frequency >= 3` and `success_rate >= 0.8` whose successful procedure is stable across members.
2. **Automation** — a cluster whose successful procedure repeats an identical `tool_sequence` in `>= 2` entries and contains no human-approval step.
3. **Knowledge gap** — a cluster with `frequency >= 3` and `success_rate < 0.5`, proposing documentation rather than automation.

Each proposal file:

```markdown
---
id: {proposal_id}
created: {timestamp}
source_window: {window_start}/{window_end}
source_hashes: [{task_type_hash}, ...]
rank: {n}
type: prompt_template | automation | knowledge_gap
applied: false
approved_by: null
applied_at: null
---

# {title}

## Rationale
{why this cluster warrants reuse or automation, with frequency and success figures}

## Proposed artifact
{the template body or automation definition, in full}

## Source entries
{list of contributing entry IDs}

## Risk notes
{side effects, irreversible steps, or dependencies}

## Approval
Set `applied: true` only after human review. Do not self-approve.
```

## Constraints

- **`applied` is always `false` on write.** The agent has no code path that sets it to `true`.
- The agent writes only to `knowledge/SYNTHESIS.md` and `proposals/`. It does not edit existing prompts, automations, or knowledge base entries.
- Proposals are never overwritten; if a proposal with the same `source_hashes` already exists and is unapplied, the run increments its `seen_in_runs` counter instead of creating a duplicate.
- Every run appends one line to `logs/synthesizer.log`: timestamp, entries analyzed, clusters emitted, proposals written, skipped duplicates.