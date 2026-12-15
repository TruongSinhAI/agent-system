`agent kb` — knowledge-base curation commands.

Adds the `kb` command group to the agent CLI:

    agent kb list [--type procedure|fact|constraint] [--sort hit_count]
    agent kb search "query" [--top-k 5]
    agent kb promote <task_id>
    agent kb promote --min-hits 3 --sort frequency|score --limit 25
    agent kb promote [--min-count 5] [--min-confidence 0.8] [--dry-run]
    agent kb promote [--min-hits 5] [--top 20] [--apply]
    agent kb promote [--window 7d] [--min-occurrences 3] [--dry-run]
    agent kb demote --stale-days 90
    agent kb prune --stale 90d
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

Output goes to `proposals/promoted_rules.md`, with one block per candidate
signature and a `<!-- promote: yes|no -->` marker that a reviewer flips to
accept or reject the entry.  `kb promote --apply` then appends every entry
marked `yes` to `rules/promoted.md` and records the source entry IDs behind
each accepted rule, so the provenance of every promoted instruction survives
the review.

Supporting flags for the proposal form:

    --min-hits <n>  minimum hit_count for a signature to be proposed
                    (default 5)
    --top <n>       maximum number of signatures to propose, by hit count
                    (default 20)
    --apply         append the entries marked `<!-- promote: yes -->` in
                    proposals/promoted_rules.md to rules/promoted.md and
                    record their source entry IDs

`kb promote` has a fourth, windowed trace form that works from recent task
traces instead of curated entries.  It reads the traces from the last
`--window` (default `7d`), clusters them by `task_type` plus a normalized
tool-call sequence (arguments and ids stripped, order preserved), and for
every cluster with at least `--min-occurrences` (default 3) traces and a 100%
success rate, drafts a knowledge entry through a distillation prompt.  The
drafts are printed as a diff for review, and the accepted ones are appended to
`knowledge/base.jsonl` carrying their confidence score and the evidence
`task_ids` that produced them.

    agent kb promote --window 7d --min-occurrences 3
    agent kb promote --window 30d --min-occurrences 5 --dry-run

Supporting flags for the windowed form:

    --window <d>            trace window to read from (default 7d)
    --min-occurrences <n>   minimum traces in a cluster to draft an entry
                            (default 3)
    --dry-run               print the proposed-entry diff; write nothing

Malformed trace input — a line that does not parse as a trace record — aborts
the run with exit code 1 and reports the offending line number.

`kb prune` is the maintenance counterpart to the windowed form: it walks
`knowledge/base.jsonl` and decays the confidence of every entry that has not
been hit for `--stale` (default `90d`) or more, by 0.1 per 30 days of inactivity,
then archives any entry whose confidence falls below 0.2.

    agent kb prune --stale 90d
    agent kb prune --stale 30d --dry-run

    --stale <d>  inactivity threshold before decay begins (default 90d)

`kb demote` is the inverse operation: it archives rules from
`knowledge/rules.yaml` that have stopped firing, moving them to the archive
with a reason recorded for audit.

    agent kb demote --stale-days 90
    agent kb demote --stale-days 30 --dry-run

    --stale-days <n>  archive rules with no recorded hit for n days
                      (default 90)

`kb stats` additionally prints per-rule hit-rates: for each rule in
`knowledge/rules.yaml`, the number of times it fired, the number of tasks it
was eligible for, and the resulting hit-rate, ordered from most to least
effective.  It also reports the total number of knowledge-base entries, the
`hit_count` distribution across those entries (how many entries have each
hit-count bucket), and the top-10 signatures by volume.