"""`agent kb` — knowledge-base curation commands.

Adds the `kb` command group to the agent CLI:

    agent kb list [--type procedure|fact|constraint] [--sort hit_count]
    agent kb search "query" [--top-k 5]
    agent kb promote <task_id>
    agent kb promote --min-hits 3 --sort frequency|score --limit 25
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