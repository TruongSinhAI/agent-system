## `kb`

A `kb` CLI subcommand group is registered in the main argparse/click entrypoint
(cli/main.py) alongside the existing command groups under the name `kb`, and
exposes four verbs:

- `kb search "<query>" -k 5` — embeds the query and returns the top-k entries
  from the knowledge base, each printed with its score, `seen_count`, and
  `avg_duration_ms`; the number of results is controlled by `-k` (default `5`).
- `kb add --type <t> --body <text> [--tags a,b]` — manual entry insertion,
  taking the entry type from `--type`, the entry text from `--body`, and an
  optional comma-separated tag list from `--tags`.
- `kb promote <id> --rule` — converts the knowledge entry with the given id into
  an executable rule appended to `rules/active.yaml`, preceded by a provenance
  comment linking back to the source entry id.
- `kb stats` — prints knowledge-base health metrics: the entry count, the top 10
  task types by volume, the p50 and p95 duration per type, and the total token
  cost.

The group is also documented in the README, listing every verb above with its
flags and the backing store it reads from and writes to.