# knowledge/base/tasks_2024_backfill.md

Bootstrap back-fill from today's 542 completed tasks (window: 00:00–23:59, status=completed). Clusters are by `task_type`; counts sum to 542. Durations are wall-clock ms from task start to terminal success. `retries` is mean retry count per task (0 = no retry).

## file_edit — n=186, p50=1840, p95=7320, retries=0.31, canonical sequence: [read_file, edit_file, read_file, run_tests]
Top 3 successful tool-call patterns:
1. `read_file → edit_file(exact_match) → read_file(verify)` — 141/186 (75.8%)
2. `read_file → edit_file(replace_all) → run_tests` — 24/186 (12.9%)
3. `read_file → edit_file → read_file → grep(verify_old_string_absent)` — 13/186 (7.0%)

## shell_command — n=124, p50=640, p95=4180, retries=0.18, canonical sequence: [plan_command, exec_shell, read_output]
Top 3 successful tool-call patterns:
1. `exec_shell(non_blocking=false) → read_output(tail=200)` — 88/124 (71.0%)
2. `exec_shell → read_output → exec_shell(follow_up)` — 21/124 (16.9%)
3. `exec_shell(timeout=30000) → read_output(full)` — 9/124 (7.3%)

## search_grep — n=97, p50=310, p95=1290, retries=0.09, canonical sequence: [grep, read_file, grep]
Top 3 successful tool-call patterns:
1. `grep(regex) → read_file(top_hit)` — 64/97 (66.0%)
2. `grep(regex, glob=**/*.py) → grep(narrower)` — 19/97 (19.6%)
3. `grep(regex) → read_file → grep(sibling_symbol)` — 8/97 (8.2%)

## web_fetch — n=48, p50=2210, p95=9840, retries=0.71, canonical sequence: [http_get, parse_html, http_get]
Top 3 successful tool-call patterns:
1. `http_get → parse_html(selectors) → http_get(next_page)` — 22/48 (45.8%)
2. `http_get(retry_after=2s) → parse_html` — 14/48 (29.2%)
3. `http_get → parse_markdown` — 6/48 (12.5%)

## test_run — n=39, p50=11250, p95=48600, retries=0.44, canonical sequence: [run_tests, parse_failures, edit_file, run_tests]
Top 3 successful tool-call patterns:
1. `run_tests(suite) → parse_failures → edit_file → run_tests(only_failed)` — 18/39 (46.2%)
2. `run_tests(-k filter) → parse_failures` — 11/39 (28.2%)
3. `run_tests(full) → parse_failures → run_tests(retry_flaky)` — 5/39 (12.8%)

## lint_fix — n=27, p50=2760, p95=10400, retries=0.52, canonical sequence: [run_linter, edit_file, run_linter]
Top 3 successful tool-call patterns:
1. `run_linter → edit_file(per_rule) → run_linter` — 15/27 (55.6%)
2. `run_linter(--fix) → run_linter(verify)` — 7/27 (25.9%)
3. `run_linter → read_file → edit_file → run_linter` — 3/27 (11.1%)

## git_commit — n=15, p50=1480, p95=5320, retries=0.13, canonical sequence: [git_status, git_diff, git_add, git_commit]
Top 3 successful tool-call patterns:
1. `git_status → git_diff → git_add(paths) → git_commit(msg)` — 11/15 (73.3%)
2. `git_diff → git_commit(msg, amend)` — 2/1