# ai-learn

`ai-learn` manages the knowledge base built from the task log. It mines recurring task
patterns into durable entries, tracks which entries were captured automatically versus
promoted by a human, and demotes entries that stop being used.

```
ai-learn mine   [--since <dur>] [--min-count <n>] [--format md|json] [--dry-run]
ai-learn review [--pending] [--format md|json] [--dry-run]
ai-learn prune  [--stale <dur>] [--format md|json] [--dry-run]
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

## system learn

`system learn` is the CLI surface for operating the knowledge base end to end: harvest
candidates from successful traces, promote them into trusted playbooks, retire stale
entries, and report on the health of the corpus. It is a thin wrapper over the same
store and the same `--dry-run` / `--format` flags as `ai-learn`.

```
system learn harvest [--since 7d] [--format md|json] [--dry-run]
system learn promote --entry <id> [--format md|json] [--dry-run]
system learn prune   [--stale 30d] [--format md|json] [--dry-run]
system learn stats   [--format md|json]
```

| Subcommand | Default window | Effect |
| --- | --- | --- |
| `harvest --since <dur>` | `7d` | Pull successful traces from the task log and emit candidate knowledge entries with `status: pending`. |
| `promote --entry <id>` | — | Mark one entry as a trusted playbook (`status: trusted`); it is admitted to the active index unconditionally. |
| `prune --stale <dur>` | `30d` | Retire entries not retrieved in `dur` by setting `status: demoted` and dropping them from the active index. |
| `stats` | — | Print entry counts by status, hit rate, and average retrieval rank. Read-only. |

`harvest` selects only traces that completed successfully, groups them by the same
normalized signature used by `ai-learn mine`, and writes one candidate per signature.
Existing signatures are updated rather than duplicated, so repeated nightly runs are
idempotent.

`promote` requires `--entry <id>`; promoting an unknown id is an error, and promoting an
already-trusted entry is a no-op that reports `unchanged`.

`prune` and `harvest` are the two ends of the same lifecycle: `harvest` refills the
corpus, `prune` retires what nothing retrieves. A pruned entry that is later re-harvested
returns as `pending` and must be promoted again.

`--dry-run` is available on `harvest`, `promote`, and `prune`. It prints the diff of
proposed entries — additions, updates, promotions, demotions — and writes nothing.

```
$ system learn harvest --since 7d --dry-run
scan: 63 successful traces in window (2024-05-08..2024-05-15)
  + new   fix-flaky-test-retry       status=pending
  ~ update run-lint-before-commit    hits 11->14
diff: 1 added, 1 updated
(nothing written)
```

```
$ system learn promote --entry e-0142
promoted e-0142 fix-flaky-test-retry  pending -> trusted
```

```