# ai-learn

`ai-learn` manages the knowledge base built from the task log. It mines recurring task
patterns into durable entries, tracks which entries were captured automatically versus
promoted by a human, and demotes entries that stop being used.

```
ai-learn mine   [--since <dur>] [--min-count <n>] [--format md|json] [--dry-run]
ai-learn review [--pending] [--format md|json] [--dry-run]
ai-learn prune  [--stale <dur>] [--format md|json] [--dry-run]
```

`learn` is a new top-level command registered on the same entry point as a subparser
alongside `mine`, `review`, and `prune`:

```
learn top     --metric duration|tokens|retries [--limit 10] [--format md|json]
learn dup     [--threshold 0.85] [--format md|json]
learn distill [--since 7d] [--format md|json] [--dry-run]
learn export  [--format md|json]
```

`system learn` is the operator-facing front end over the same store:

```
system learn harvest [--since <dur>] [--format md|json] [--dry-run]
system learn promote --entry <id> [--format md|json] [--dry-run]
system learn prune   [--stale <dur>] [--format md|json] [--dry-run]
system learn stats   [--format md|json]
```

Global flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--dry-run` | off | Print the diff that would be written; do not touch the knowledge base. |
| `--format md\|json` | `md` | Output/entry serialization format. |
| `--log <path>` | `~/.ai/tasks.log` | Task log to read from. |
| `--kb <path>` | `~/.ai/knowledge/` | Knowledge base directory. |

---

## ai-learn mine

Scans the task log, groups tasks by normalized signature, and emits an entry only for
signatures seen at least `--min-count` times.

```
ai-learn mine [--since 7d] [--min-count 3] [--format md|json] [--dry-run]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--since <dur>` | `7d` | Only consider tasks newer than now minus `dur`. |
| `--min-count <n>` | `3` | Minimum occurrences of a signature required to emit an entry. |
| `--format md\|json` | `md` | Entry serialization. |

Signature normalization: lowercase, strip timestamps/IDs/paths/quoted literals, collapse
whitespace and punctuation runs, then hash. Two tasks share a signature when their
normalized forms are equal.

Emission rules

- A signature with `count < min_count` produces no entry and is reported as skipped.
- An existing entry for the same signature is updated (hit count, last-seen) rather than
  duplicated.
- New entries are written with `status: pending` — auto-captured, not yet promoted.

Example

```
$ ai-learn mine --since 7d --min-count 3 --dry-run
scan: 148 tasks in window (2024-05-08..2024-05-15)
signatures: 22
  + new   fix-flaky-test-retry      count=6   status=pending
  ~ update run-lint-before-commit   count=11  hits 4->11
  - skip  rebuild-index             count=2   < min-count 3
diff: 1 added, 1 updated, 20 skipped
```

## ai-learn review

Lists candidate entries — those auto-captured with `status: pending` and not yet promoted.

```
ai-learn review --pending [--format md|json] [--dry-run]
```

`--pending` filters to `status: pending` only. Without it, all entries are listed.
Promotion is a separate step (`ai-learn promote <id>`); `review` never writes.

```
$ ai-learn review --pending
id            signature                     hits  captured
e-0142        fix-flaky-test-retry          6     2024-05-15
e-0143        gate-on-ci-before-merge       4     2024-05-14
2 pending
```

## ai-learn prune

Demotes entries with no hits in the given window.

```
ai-learn prune [--stale 30d] [--format md|json] [--dry-run]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--stale <dur>` | `30d` | Entries whose `last_hit` is older than now minus `dur` are demoted. |

Demotion sets `status: demoted` and moves the entry out of the active index. Demoted
entries are retained; a later `mine` that re-matches the signature re-promotes them to
`pending`.

```
$ ai-learn prune --stale 30d --dry-run
  - demote e-0091 normalize-env-paths   last_hit 2024-03-02 (74d)
  - demote e-0117 backoff-on-429        last_hit 2024-04-01 (44d)
diff: 2 demoted, 41 kept
```

---

## learn

`learn` is a new command wired into the existing entry point as a subparser alongside
`mine`, `review`, and `prune`. It answers questions about the task corpus rather than
mutating entries, with the exception of `distill`, which proposes rules for human
approval.

```
learn top     --metric duration|tokens|retries [--limit 10] [--format md|json]
learn dup     [--threshold 0.85] [--format md|json]
learn distill [--since 7d] [--format md|json] [--dry-run]
learn export  [--format md|json]
```

### learn top

Ranks task types by a cost metric so the slowest or most expensive work is visible.

```
learn top --metric duration|tokens|retries [--limit 10] [--format md|json]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--metric <m>` | required | Ranking metric: `duration`, `tokens`, or `retries

---

## agent learn

`agent learn` runs a retrospective pass over the knowledge base. Unlike `ai-learn mine`,
which reads the raw task log, it reads `knowledge/entries.jsonl` and collapses the entries
for each task type into a single playbook.

```
agent learn [--since 7d] [--task-type X] [--min-count 3] [--apply] [--diff]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--since <dur>` | `7d` | Only consider entries whose `last_hit` is newer than now minus `dur`. |
| `--task-type X` | all types | Restrict the pass to a single task type; by default every type present in the store is processed. |
| `--min-count <n>` | `3` | Minimum entries in a task-type group required before a playbook is emitted. Smaller groups are reported as skipped. |
| `--apply` | off | Write the top 10 playbooks into the system prompt's strategy section. |
| `--diff` | off | Show what changed in each playbook since the last run instead of the full text. |

Behavior

1. Read `knowledge/entries.jsonl` and group entries by `task_type`.
2. Within each group, extract the most frequent tool-call sequence (the modal n-gram over
   the recorded `tools` arrays, ties broken by lowest median