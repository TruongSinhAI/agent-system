## `kb`

A `kb` CLI subcommand group is registered in the main argparse entrypoint
(cli/main.py) alongside the existing command groups, and exposes the following
six subcommands:

- `kb add <kind> <key> --value ... --tags a,b` — manual capture: appends a new
  entry to the store under the given `kind` (e.g. `pattern`, `rule`, `note`) and
  `key`, storing `--value` as the entry's payload and the comma-separated
  `--tags` as its tag list, and linking it to the originating trace when run
  from inside a task.
- `kb search <query> [--k N]` — the retrieval verb of the group: runs a fuzzy
  substring plus token-overlap match over the stored keys and values, and prints
  the top matches with their similarity score, most similar first, up to `--k`
  (default 5) results.
- `kb list --kind pattern --sort hits` — tabular dump of entries: prints one row
  per entry (key, kind, hit count, last-used date), optionally restricted to a
  single `--kind` cluster and ordered by `--sort` key, where `hits` orders by
  descending retrieval count (default order is by key).
- `kb promote <id> --confidence 0.9` — marks the entry with the given `<id>` as
  canonical/pinned, stamping it with the supplied `--confidence` score so it is
  always injected into the planning prompt, regardless of query similarity.
- `kb prune --stale-days 30` — drops entries that have not been retrieved or
  reused for the given `--stale-days` window (default `30`), reporting how many
  entries were removed.
- `kb export --json out.json` — serialises the whole store to the path given by
  `--json` as a JSON document (entries, tags and hit counts), for backup or
  hand-off to another machine.

Every `kb` invocation, whichever verb runs, finishes by printing a one-line
summary of the knowledge-base size and the top-5 most-hit entries.