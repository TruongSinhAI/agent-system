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