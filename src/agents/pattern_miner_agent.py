# Pattern Miner Agent

Weekly agent that mines the knowledge base for recurring work and turns it into
concrete automation and skill proposals.

**Invocation**

```bash
agent mine --week current          # mine the current ISO week
agent mine --week 2024-W07         # mine a specific week
agent mine --week current --dry-run  # render reports without appending to backlog
```

Runs weekly (Monday 06:00) as a scheduled job. Idempotent per week: re-running
`--week current` overwrites that week's report sections and de-duplicates
backlog entries by fingerprint.

---

## 1. Input

Reads all KB entries whose `created_at` falls inside the target week:

| Field | Use |
|---|---|
| `task_type` | Primary clustering key (coarse bucket) |
| `intent_embedding` | Secondary clustering key (semantic refinement) |
| `tools_used[]` | Tool-count / breadth signal |
| `cost` | Token + tool cost, used for average cost per pattern |
| `score` | Outcome quality signal (0–1) |
| `title`, `summary` | Human-readable exemplars |

---

## 2. Clustering

1. Bucket entries by `task_type`.
2. Within each bucket, cluster `intent_embedding` vectors (HDBSCAN, cosine
   distance, `min_cluster_size=3`) so that a single `task_type` can yield
   several distinct intents, and near-identical intents across types can be
   merged into one pattern.
3. Each resulting cluster is a **pattern**:

```
pattern = {
  id:            sha1(task_type + sorted(exemplar_titles))[:10],
  label:         <derived from top TF-IDF terms across cluster>,
  task_type:     str,
  size:          int,          # frequency
  avg_cost:      float,
  avg_score:     float,
  tool_hist:     Counter[int], # distribution of tools_used length
  exemplars:     [entry_id x3]
}
```

A pattern is **recurring** when `size >= 3`. It is **stable** when it has also
appeared in at least two prior weeks (checked against the backlog file).

---

## 3. Output 1 — `reports/automations.md`

Top 10 recurring patterns, ranked by `frequency × (avg_cost / median_cost)`,
i.e. frequent *and* expensive work surfaces first.

Template:

```markdown
# Automation Candidates — week {{week}}

Generated {{timestamp}} · {{n_entries}} KB entries · {{n_patterns}} clusters

## 1. {{label}}
- **Frequency:** {{size}} occurrences ({{delta_vs_last_week}} vs last week)
- **Average cost:** {{avg_cost}} ({{avg_cost_total}} total across week)
- **Average score:** {{avg_score}}
- **Tool spread:** {{mode_tools}} tools (p95 {{p95_tools}})
- **Exemplars:** {{exemplar_links}}

**Proposal:** {{one of: templated skill | scheduled job | prompt template |
tool wrapper}} — {{concrete, actionable description: what the artifact is,
its inputs, and which step it replaces}}

**Estimated saving:** {{projected_cost_delta}}/week
**Confidence:** {{high|medium|low}} — {{rationale}}
```

Proposal selection rules:

| Condition | Proposal |
|---|---|
| `stable` and tool spread is fixed (`tool_hist` has one dominant mode) | **Templated skill** — parameterize the repeated tool chain |
| Occurs on a calendar-like cadence (spread evenly across days) | **Scheduled job** — run unattended, report on failure |
| Same first 2 tools, varying tail | **Prompt template** — fix the opening context, leave tail open |
| Same single tool invoked with varied args | **Tool wrapper** — thin CLI/MCP wrapper with typed args |

The top 10 is capped; overflow patterns are listed under `## Also observed`
without full proposals.

---

## 4. Output 2 — `reports/gaps.md`

Clusters that indicate a missing capability rather than a missing automation.

Flag a cluster as a **gap** when either condition holds:

- **Breadth:** ≥60% of entries in the cluster used **more than 3 tools**
- **Quality:** `avg_score < 0.6`

(Both conditions may hold; the entry then lists both reasons.)

Template:

```markdown
# Skill Gaps — week {{week}}

## G1. {{label}}
- **Reason:** {{>3 tools on 78% of runs | avg score 0.42}}
- **Frequency:** {{size}} · **Avg cost:** {{avg_cost}} · **Avg score:** {{avg_score}}
- **Tool chain (modal):** {{tools_used joined with " → "}}
- **Failure signature:** {{most common error/abandonment note across cluster}}
- **Exemplars:** {{exemplar_links}}

**Candidate skill:** {{proposed name}} — {{scope statement}}
**Interface sketch:** `{{skill_name}}(input) -> output`
**Why not an existing skill:** {{nearest existing skill, if any, and why it falls short}}
**Effort:** {{S|M|L}}
```

Gaps are ordered by `size × (1 - avg_score) × avg_cost`.

---

## 5. Rolling backlog

Both reports append (never truncate) to `backlog/automation-backlog.md`:

```markdown
## {{week}} — {{timestamp}}

| Fingerprint | Type | Label | Freq | Avg cost | Avg score | Action | Status |
|---|---|---|---|---|---|---|---|
| {{id}} | automation | {{label}} | {{size}} | {{avg_cost}} | {{avg_score}} | {{proposal}} | new |
| {{id}} | gap | {{label}} | {{size}} | {{avg_cost}} | {{avg_score}} | {{candidate skill}} | new |
```

- **Fingerprint** = pattern `id`; a re-observed pattern updates the existing
  row's `Freq`/`Avg cost` and sets `Status` to `recurring (n weeks)` instead of
  adding a duplicate.
- Rows are sorted `new` → `recurring` → `done` → `wontfix`; `done`/`wontfix`
  rows are preserved and never regenerated.
- `Status` is edited by hand; the agent only writes `new` and `recurring`.

---

## 6. Failure modes

| Failure | Behaviour |
|---|---|
| Fewer than 3 KB entries in week | Emit both reports with a `## Insufficient data` note; do not touch the backlog |
| Embedding model changed mid-history | Re-embed the trailing 4 weeks, log a `recluster` row, treat all patterns as `new` |
| Report write succeeds, backlog append fails | Fail the run; reports are regenerated from the same in-memory state on retry |
| Cluster larger than 200 entries | Sub-split at `min_cluster_size=20` and note the split in the report |

---

## 7. Acceptance

- [ ] `agent mine --week current` writes both reports and appends one backlog row per distinct pattern.
- [ ] `reports/automations.md` contains at most 10 full proposals, each with a concrete artifact name.
- [ ] `reports/gaps.md` contains no cluster with `avg_score >= 0.6` **and** ≤3 tools on ≥60% of runs.
- [ ] Re-running the same week produces an identical backlog diff.
- [ ] Hand-edited `Status` values survive a re-run.