# Compounding Value — Dashboard Widget & Weekly Digest

## 1. Widget: `Compounding Value`

Placement: dashboard, row 1, right of `System Health`. Panel id `compounding_value`.

### (a) KB entries added
- `kb_added_this_week`: count of `kb_entries` with `created_at >= now() - 7d`.
- `kb_cumulative`: count of all `kb_entries`.
- Rendered as `+N this week / M total`.

### (b) Reuse rate
- `kb_entries_hit`: cumulative total from `kb_entries_hit`.
- `tasks_total`: cumulative completed tasks.
- `reuse_rate = kb_entries_hit / tasks_total`. Guard: if `tasks_total == 0`, render `n/a` rather than dividing by zero.

### (c) Estimated time/cost saved
```
saved = sum over kb_entries_hit rows of (baseline_cost - actual_cost)
```
`baseline_cost` is the cost recorded on the hit's originating task before the KB entry was applied; `actual_cost` is the cost after. Both are stored on the hit row so the sum is reproducible. Displayed in both units: `~Xh / $Y saved`.

### (d) Top 5 most-reused patterns
Group `kb_entries_hit` by `pattern_id`, order by `count(hit) desc`, limit 5. Each row shows pattern name, hit count, and per-pattern saved cost. Ties broken by most recent hit.

### (e) Near-miss count trend
`near_misses` per ISO week, last 8 weeks, as a sparkline. Slope is labeled `rising`, `flat`, or `falling`.

## 2. No-signal state

When `kb_entries == 0` **and** `failures == 0`, the widget renders the panel with no charts and this exact copy:

```
0 failures, 0 KB entries — system is running but not learning
```

This is a deliberate state, not an error. It is not suppressed, not styled as a warning, and not replaced by a spinner. Any other zero-combination (e.g. 0 failures with 3 KB entries) renders the normal widget.

## 3. Weekly digest

- Command: `agent digest --weekly`
- Schedule: every Monday 09:00 local, via the configured scheduler.
- Channel: the channel set in `digest.channel` config. If unset, the digest is written to file only and the run logs `channel unset, file-only`.
- Archive: appended to `reports/weekly/<YYYY>-W<WW>.md`. Append, never overwrite; a re-run on the same week appends a new timestamped block.
- Contents: sections (a)–(e) above, plus the no-signal line if that state applies.

## 4. Failure handling

- Missing `baseline_cost` on a hit row: exclude that row from the saved sum and count it in `saved_unpriced_hits`, surfaced as a footnote on the widget.
- Empty week for (d): render `no reuse recorded this week`.
- Digest failure does not block the widget; the widget computes live.

## 5. Widget: `Compounding` (four panels)

Placement: dashboard, row 2, full width. Panel id `compounding`. Panels are numbered P1–P4 below and are rendered in that order.

### P1 — KB entries and week-over-week delta
- `kb_entries_this_week`: count of `kb_entries` with `created_at >= now() - 7d`.
- `kb_entries_last_week`: count of `kb_entries` with `created_at >= now() - 14d and created_at < now() - 7d`.
- `kb_delta = kb_entries_this_week - kb_entries_last_week`, rendered with an explicit sign and a delta chip: `+7 (was 4)`, `-2 (was 9)`, or `0 (was 3)`.
- Guard: when `kb_entries_last_week == 0`, the percentage change is not computed; render `new` instead of `+∞`.

### P2 — Template reuse rate trend line
- Reuse rate per week over the last 12 weeks: `hits_in_week / tasks_in_week`, where `hits_in_week` counts `kb_entries_hit` rows and `tasks_in_week` counts completed tasks in that week.
- Rendered as a line chart with a dashed 12-week mean overlay.
- Guard: weeks where `tasks_in_week == 0` are gaps in the line, not zeros — do not interpolate across them.

### P3 — Top 10 recurring task_types
- Group completed tasks by `task_type`, order by `count desc`, limit 10.
- Each row shows: `task_type`, `count`, and `median latency` (median of `duration_ms` over that `task_type` in the trailing 30 days, rendered in seconds).
- Ties broken by most recent completion.

### P4 — New capability candidates
- Filter: `task_types` with `count >= 10` in the trailing 30 days **and** no template registered for that `task_type`.
- Each row shows `task_type`, `count`, and median latency, plus a one-click **promote** action.
- Promote action: `POST /api/templates/promote` with `{ task_type }`. It creates a draft template seeded from the most recent successful task of that `task_type` and returns the draft id; the row then re-renders with the promote button replaced by a link to the draft. The action is idempotent — a second click on an already-promoted `task_type` returns the existing draft id and does not create a duplicate.
- Empty state: `no candidates — every recurring task_type has a template`.

## 6. Weekly job for Compounding numbers

- Command: `agent compounding --weekly`
- Schedule: every Monday 09:00 local, after the weekly digest job, via the configured scheduler.
- Output: `reports/weekly/<date>.md`, where `<date>` is the ISO date of the run (`YYYY-MM-DD`). Append, never overwrite; a re-run on the same date appends a new timestamped block.
- The job writes the same four numbers the widget shows, one line each, so the trend is preserved over time:

```
## <YYYY-MM-DD>T<HH>:<MM> local
kb_entries_this_week: <n>
kb_entries_last_week: <n>
reuse_rate: <0.00|n/a>
top_task_types: <task_type>:<count>, ... (up to 10)
candidates: <task_type>:<count>, ...
```

- These lines are the source of truth for P1's delta and P2's trend line on subsequent runs; the widget backfills history from these files when its in-memory window is shorter than 12 weeks.
- Failure handling: a missing or unparseable prior block is skipped, not fatal; the job still writes the current run's block and logs `prior block unreadable`.