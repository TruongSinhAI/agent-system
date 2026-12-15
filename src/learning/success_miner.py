# SuccessPatternMiner

Nightly companion to the failure analyzer. Where the failure analyzer learns from what broke,
the SuccessPatternMiner learns from what *worked* — and only promotes a strategy into
`knowledge/base/patterns/` when it is both **frequent** and **materially better** than the
cohort baseline.

---

## 1. Scope

| In scope | Out of scope |
|---|---|
| Completed-task log ingestion + normalization | Failure/exception mining (see `FailureAnalyzer`) |
| Candidate clustering over a sliding window | Any write to active rules without human approval |
| Frequency + lift scoring | Model training / embedding-based similarity |
| Candidate emission + `--dry-run` approval flow | Real-time (streaming) mining |

---

## 2. Pipeline

```
completed_tasks.log
        │
        ▼
  [1] ingest + normalize ──► window filter (--window 7d)
        │
        ▼
  [2] cluster by signature
        │
        ▼
  [3] score: frequency + lift vs cohort baseline
        │
        ▼
  [4] gate: count >= 5  AND  lift > 15%
        │
        ▼
  [5] emit candidates ──► knowledge/base/patterns/*.md  (frontmatter + body)
        │
        ▼
  [6] append to knowledge/base/index.json
        │
        ▼
  [7] human approve / reject  (insights mine --dry-run)
```

Runs nightly at `02:30` local, immediately after `FailureAnalyzer` completes
(ordered dependency: `success_pattern_miner.after = failure_analyzer`).

---

## 3. Signature (cluster key)

A task is reduced to a canonical tuple:

```
signature = (
  task_type,            # e.g. "refactor", "testgen", "summarize"
  tool_chain,           # ordered, deduped: ["read_file","edit_file","run_tests"]
  prompt_template_id,   # template hash/id, never raw prompt text
  duration_bucket,      # coarse bucket: <30s | 30-120s | 2-10m | >10m
  retry_count           # exact integer, 0..N
)
```

`duration` is bucketed (not raw) so that clusters remain stable and comparable; the raw
median is retained in the pattern body as evidence, not in the signature.

Signature is serialized deterministically (sorted keys, canonical JSON) and hashed to
produce `pattern_id`.

---

## 4. Scoring

For each cluster `c` in window `W`:

```
support(c)   = count(c) / count(all completed tasks in W)
baseline(m)  = median(m over all completed tasks in W)      # m ∈ {wall_clock, token_cost}
lift_pct(c)  = 100 * (baseline(m) - metric(c)) / baseline(m)
```

- Computed independently for `wall_clock` and `token_cost`.
- A cluster "outperforms" if **either** metric exceeds the threshold.
- `lift_pct` recorded in frontmatter is the **maximum** of the two (the winning metric is
  named in `winning_strategy`).
- Clusters whose baseline cell contains < 30 samples are marked `low_confidence` and are
  never auto-emitted, even if they pass the gate.

---

## 5. Promotion gate (both required)

| Gate | Threshold | Notes |
|---|---|---|
| Minimum support | `sample_size >= 5` | hard floor, non-configurable |
| Relative gain | `lift_pct > 15` | on wall_clock **or** token_cost |
| Confidence | baseline cell `n >= 30` | else `low_confidence`, emit to candidates only |

Anything failing a gate is written to the candidate ledger but **not** to
`knowledge/base/patterns/`.

---

## 6. Emitted artifact

Path: `knowledge/base/patterns/<pattern_id>.md`

```markdown
---
pattern_id: pmt-7f3a91c2
trigger_signature:
  task_type: refactor
  tool_chain: [read_file, edit_file, run_tests]
  prompt_template_id: tmpl_refactor_v3
  duration_bucket: 2-10m
  retry_count: 0
winning_strategy: "batch edits before running tests; avoids per-edit test invocation"
sample_size: 23
lift_pct: 31.4
first_seen: 2024-05-02T02:31:04Z
last_seen: 2024-05-08T02:30:51Z
---

## Evidence

- window: 7d
- baseline wall_clock (median): 412s  →  cluster median: 283s
- baseline token_cost (median): 18,400 → cluster median: 17,950
- winning metric: wall_clock

## Notes

Auto-mined by SuccessPatternMiner. Awaiting human approval before activation.
```

Frontmatter keys are fixed and ordered:
`pattern_id, trigger_signature, winning_strategy, sample_size, lift_pct, first_seen, last_seen`.

`first_seen` / `last_seen` are **preserved** on re-mining: an existing pattern is updated
in place (bumping `last_seen` and `sample_size`) rather than duplicated.

---

## 7. Index

`knowledge/base/index.json` — append-only merge, idempotent on `pattern_id`:

```json
{
  "version": 2,
  "updated_at": "2024-05-09T02:31:10Z",
  "patterns": [
    {
      "pattern_id": "pmt-7f3a91c2",
      "path": "knowledge/base/patterns/pmt-7f3a91c2.md",
      "status": "candidate",
      "sample_size": 23,
      "lift_pct": 31.4,
      "winning_metric": "wall_clock",
      "first_seen": "2024-05-02T02:31:04Z",
      "last_seen": "2024-05-08T02:30:51Z"
    }
  ]
}
```

`status` ∈ `candidate | active | rejected | superseded`. The miner may only write
`candidate`; activation is a human action.

---

## 8. CLI

```
insights mine --window 7d --dry-run
```

| Flag | Default | Meaning |
|---|---|---|
| `--window` | `7d` | sliding lookback (`7d`, `24h`, `30d`) |
| `--dry-run` | off | compute + print candidates; **no** writes to `patterns/` or `index.json` |
| `--min-support` | `5` | override floor (cannot go below 5) |
| `--min-lift` | `15` | override threshold (percent) |
| `--limit` | all | cap printed candidates |

Behavior:

1. Without `--dry-run`: writes qualifying patterns to disk and merges into `index.json`.
2. With `--dry-run`: prints each candidate and prompts

   ```
   [1/N] pmt-7f3a91c2  lift 31.4% (wall_clock)  n=23  ← candidate
         strategy: batch edits before running tests
         approve / reject / skip? [a/r/s]
   ```

   Approvals in dry-run are recorded in the candidate ledger only; the pattern still
   requires a non-dry-run pass (or explicit `insights approve <pattern_id>`) to become an
   active rule.

---

## 9. Safety rails

- **No raw prompts** are