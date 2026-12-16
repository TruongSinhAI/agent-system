## `kb`

A `kb` CLI subcommand group is registered in the main argparse entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
thirteen subcommands:

- `kb add --task-type T --resolution "..." [--tags a,b]` — manual capture:
  appends a new entry to `entries.jsonl`, recording the task type, the
  resolution text (stored as the entry's solution) and the comma-separated
  `tags`, and linking it to the originating trace when run from inside a task.
- `kb list --limit N` — enumerates stored entries, printing each entry's
  signature, its `use_count` and its `avg_duration`, most-reused first,
  truncated to the top `--limit` (default 20) rows.
- `kb search <query> [--k 5] [--tag X]` — the retrieval verb of the group: runs
  a fuzzy substring plus token-overlap match over the intent text of
  `entries.jsonl`, optionally restricted to entries carrying `--tag`, and
  prints the top matches with their similarity score and resolution, most
  similar first, up to `--k` (default 5) results.
- `kb query "<task description>" --top-k 5` — semantic retrieval over prior
  successful traces: embeds the free-text task description and compares it
  against the stored `task_signature` + `tool_sequence` of every successful
  trace, returning the `--top-k` (default 5) most similar traces with their
  similarity score, resolution and tool sequence. It is also wired into the
  agent's task-planning step, which prepends up to 3 of the retrieved traces
  as few-shot examples in the planning prompt.
- `kb stats` — prints the entry count, the entry growth rate (entries added per
  day over the trailing window), the top task types by cluster size, the top
  tags by frequency, the top-10 most reused signatures by `use_count` together
  with their `avg_duration`, the most-retrieved entries by `hit_count`, the
  hit-rate (share of entries retrieved at least once), the top clusters by
  `task_type` (cluster size and share of the corpus), and the stale entries
  (unused for more than 30 days).
- `kb promote --id <id> [--rule]` — marks an entry as canonical/pinned so it is
  always injected into the planning prompt, regardless of query similarity.
  With `--rule` (equivalently `kb promote <id> --as rule`), the entry is
  converted into a permanent rule: the candidate is written into
  `rules/knowledge.md` with provenance — the originating entry IDs, the
  supporting evidence counts, the `task_type` cluster and the promotion date —
  and the new rule is registered in `rules/index.json`.
- `kb distill [--apply] [--min-support 5]` — the induction verb of the group:
  clusters knowledge entries by `task_type`, finds patterns occurring in at
  least `--min-support` entries (default 5) within a cluster — the same tool
  sequence, the same retry count and the same output shape — and emits each
  pattern as a candidate rule in markdown to `rules/candidates/*.md`, carrying
  a confidence score and the list of supporting entry IDs. Every candidate is
  also persisted as one JSON line in `kb/candidates.jsonl`, so promotion is a
  deliberate human/agent decision rather than automatic noise. With `--apply`, a
  candidate is promoted into `rules/active.md` (appending the rule body and
  recording the promotion in the rule's front matter) instead of only being
  written to `rules/candidates/`.
- `kb distill --since 7d --min-count 3` — clusters episode entries by
  tool-call signature over the trailing `--since` window (default `7d`),
  extracts the recurring patterns that occur in at least `--min-count` episodes
  (default 3), and promotes each cluster into a durable `pattern` entry with
  fields {signature, frequency, avg_duration_ms, avg_tokens,
  recommended_prompt_snippet}; prints a table of the top 10 patterns by
  frequency and writes them to `knowledge/patterns.jsonl`.
- `kb harvest --since 7d [--dry-run]` — backfills entries from the execution
  logs: it replays the trailing `--since` window (default `7d`) of raw collector
  records, clusters them by `task_type` + `prompt_hash`, and emits each cluster
  as a candidate rule with its supporting evidence counts into
  `kb/candidates.jsonl`; with `--dry-run` the candidates are only printed.
- `kb ingest [--since 7d] [--limit N]` — runs the bootstrap/mining pipeline over
  the trailing `--since` window (default `7d`) of collector records and
  execution logs, mining candidate entries and rules, and de-duplicates them by
  `task_signature` so that a signature is stored only once (the newest
  occurrence wins, with the earlier evidence folded into its `use_count`);
  `--limit` caps the number of records ingested per run (unlimited by default),
  and the run reports how many entries were added, updated and skipped as
  duplicates.
- `kb prune --stale 90d` — drops entries (and their now-orphaned candidates in
  `kb/candidates.jsonl`) that have not been retrieved or reused for the given
  `--stale` window (default `90d`), reporting how many entries were removed.

### Base knowledge store (`knowledge/base.jsonl`)

The same `kb` group carries four verbs over the base knowledge store held in
`knowledge/base.jsonl`:

- `kb search <query>` — hybrid retrieval over `knowledge/base.jsonl`, scoring
  with BM25 and optionally blending in embedding similarity, and returning the
  top-k matches together with each entry's `seen_count` and `last_used`.
- `kb promote <id>` — marks an entry as `canonical` so that it is injected into
  the system prompt for matching intents.
- `kb prune --stale 30d` — archives entries that have not been touched in the
  given number of days (default `30d`).
- `kb stats` — reports the entry count, the top-10 entries by frequency, and the
  coverage gaps, i.e. the intent clusters that have no matching entry.

A small index is persisted at `knowledge/index.json` and is rebuilt on