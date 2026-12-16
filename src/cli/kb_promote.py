`agent kb` — knowledge-base curation commands.

Adds the `kb` command group to the agent CLI:

    agent kb list [--type procedure|fact|constraint] [--sort hit_count]
    agent kb list --promoted
    agent kb search "query" [--top-k 5]
    agent kb promote <task_id>
    agent kb promote --min-hits 3 --sort frequency|score --limit 25
    agent kb promote [--min-count 5] [--min-confidence 0.8] [--dry-run]
    agent kb promote [--min-hits 5] [--top 20] [--apply]
    agent kb promote [--window 7d] [--min-occurrences 3] [--dry-run]
    agent kb promote --min-seen 5 --min-days 3
    agent kb promote --min-seen 3 --sort seen_count [--dry-run]
    agent kb promote --min-count N [--task-type T] [--dry-run]
    agent kb promote [--min-occurrences 3] [--min-success 1.0] [--dry-run]
    agent kb promote [--min-uses 3] [--min-success 0.9]
    agent kb promote [--min-uses 3] [--min-success 0.9] --dry-run
    agent kb promote [--min-count 3] [--window 7d] [--dry-run]
    agent kb promote --min-uses 3 --top 10
    agent kb promote [--min-count 3] [--task-type X]
    agent kb promote [--min-count 3] [--min-success 1.0] [--top N]
    agent kb demote --stale-days 90
    agent kb demote --stale-days 30
    agent kb prune --stale 90d
    agent kb prune --stale-days 90
    agent kb export --format json
    agent kb retire <entry_id> --reason <text>
    agent kb stats

`list` enumerates knowledge entries with optional type filtering and
sorting.  `search` performs embedding-based retrieval and prints matching
entry ids with their confidence scores.  `promote <task_id>` manually
distils a single successful trace into a procedure entry, prompting for a
parameterized template and a short rule statement.  `retire` soft-deletes an
entry while preserving audit history.  `stats` reports entry count, coverage
(percent of the last 7 days of tasks that hit a playbook), stale entries
(>30 days unhit), and the top-10 signatures by hit count.

`kb promote` has a second, batch form: with `--min-hits` it scans the
knowledge base for high-hit-count signatures and promotes them into a
curated `knowledge/playbooks/*.md` set of always-loaded instructions.  Each
playbook is rendered from the aggregated `plan_steps` of every entry sharing
a signature; conflicting steps are diffed and flagged for human review rather
than silently merged.

    agent kb promote --min-hits 3 --sort frequency|score --limit 25
    agent kb promote --min-hits 5 --diff --dry-run
    agent kb promote --min-hits 3 --archive <entry_id> [--archive ...]
    agent kb promote --min-hits 3 --emit-prompt-block

Supporting flags for the batch form:

    --dry-run            render playbooks to stdout; write nothing
    --diff               show a unified diff against the existing playbook
                         and list conflicting plan steps for review
    --archive <id>       soft-archive the named source entries after a
                         successful promotion (repeatable)
    --emit-prompt-block  print the playbook in the exact system-prompt
                         injection format used by the task-start hook

`kb promote` also has a heuristic form that operates directly on raw traces
rather than on curated entries.  It scans `knowledge/base.jsonl`, groups
traces by the pair `(intent_cluster, tool_sequence)`, and promotes any
pattern whose support and confidence clear the thresholds into
`knowledge/rules.yaml` as an executable heuristic.  Each emitted rule carries
the fields `pattern`, `action`, `support`, `confidence`, `promoted_at`, and
`source_trace_ids`, so every rule can be traced back to the traces that
produced it.

    agent kb promote --min-count 5
    agent kb promote --min-count 5 --min-confidence 0.8
    agent kb promote --min-count 10 --min-confidence 0.9 --dry-run

Supporting flags for the heuristic form:

    --min-count <n>       minimum number of supporting traces (default 5)
    --min-confidence <f>  minimum success rate over supporting traces
                          (default 0.8)
    --dry-run             print the rules that would be written to
                          knowledge/rules.yaml; write nothing

`kb promote` has a third, proposal form that groups curated entries by
`task_signature` and emits candidate rules for human review rather than
writing them straight into the rule set.  For every signature whose
`hit_count` is at least `--min-hits` (default 5), it emits a candidate rule
or prompt fragment carrying the signature, the average duration across the
grouped entries, the average tool-call count, and a generated "always do X"
instruction derived from the aggregated plan steps.  Candidates are capped at
`--top` (default 20) signatures, ordered by hit count.

    agent kb promote --min-hits 5 --top 20
    agent kb promote --min-hits 10 --top 5
    agent kb promote --apply

`kb promote` has a fourth, success-log form that reads the raw success traces
instead of the curated base.  It scans `kb/successes/*.jsonl`, groups records
by the pair `(task_type, tool_sequence)`, and promotes any pattern that
appears at least `--min-count` times (default 3) into a first-class knowledge
entry at `kb/rules/<slug>.md`, where `<slug>` is derived from the task type
and tool sequence.  Each written entry carries the fields `pattern`,
`observed_count`, `avg_duration`, `last_seen`, and `confidence`.  With
`--task-type X` the scan is restricted to a single task type.

    agent kb promote --min-count 3
    agent kb promote --min-count 3 --task-type deploy
    agent kb promote --min-count 5 --task-type refactor

Supporting flags for the success-log form:

    --min-count <n>   minimum occurrences of a (task_type, tool_sequence)
                      pattern required for promotion (default 3)
    --task-type <x>   restrict the scan to one task type

`kb promote` has a fifth, dedupe form that reads the curated entry store
directly.  It scans `knowledge/entries.jsonl`, groups records by
`dedupe_key`, and promotes any pattern meeting both thresholds into a
permanent knowledge entry at `knowledge/entries/<slug>.md`, where `<slug>` is
derived from the dedupe key.  Each written entry contains a canonical prompt
template, the ordered tool sequence, the average duration across the grouped
records, and a `verified N times` provenance footer recording how many
entries contributed to it.  The command prints a unified diff of the new and
updated entries before writing, so a promotion can be reviewed in place.

    agent kb promote --min-count 3
    agent kb promote --min-count 3 --min-success 1.0
    agent kb promote --min-count 5 --min-success 0.9 --top 10
    agent kb promote --min-count 3 --dry-run

Supporting flags for the dedupe form:

    --min-count <n>   minimum number of entries sharing a dedupe_key
                      required for promotion (default 3)
    --min-success <f> minimum success rate over the grouped entries
                      (default 1.0)
    --top <n>         cap the number of promoted patterns, ordered by group
                      size (default: no cap)
    --dry-run         print the diff of new/updated entries to stdout; write
                      nothing

The dedupe form is registered in the CLI entrypoint alongside the existing
`kb` subcommands, so it is reachable as `agent kb promote` with no additional
wiring.

`kb stats` prints the top-10 patterns by observed count, the coverage
percentage of today's tasks that matched a promoted rule, and the count of
stale rules.  It exits non-zero when coverage is below 20% of today's tasks,
so it can be