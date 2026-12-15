# Post-Task Reflection Hook

## Purpose

Capture reusable operational knowledge automatically, without requiring the operator to remember to write it down. After every completed task, a reflection pass decides whether the task produced something worth promoting into the knowledge base (KB). Decisions are recorded as *candidate* entries in `kb_staging.jsonl`; promotion into the live KB is always an explicit human or CLI action.

---

## 1. Trigger

The hook is registered as a `post_task` subscriber and runs after **every** task reaches a terminal state.

```python
# hooks/reflection.py
register_hook("post_task", reflection_hook, order=900)  # after persistence, before notification
```

Ordering contract:

- Runs **after** the task record is durably written (duration, tags, outcome are final).
- Runs **before** downstream notification/reporting hooks, so a reflection failure can be reported but must never block task completion.
- Exceptions raised inside the hook are caught, logged at `warning`, and swallowed. Task success/failure status is never mutated by reflection.

### Eligibility gate

Reflection is attempted only when **all** of the following hold:

| Condition | Rule |
|---|---|
| Task status | `success` |
| Duration known | `task.duration is not None and task.duration > 0` |
| Not already reflected | `task.reflected_at is None` (idempotency guard) |
| Rate limit | see §3 |

Tasks that fail, are cancelled, or are skipped do **not** count toward the rate-limit denominator and do not produce candidates.

---

## 2. Signal detection

A candidate is *proposed* when either signal fires. Both may fire; the entry records which ones did.

### 2.1 Duration outlier (`duration > P50`)

`P50` is the median duration of the most recent **N successful tasks of the same task type**, where `N = 200` (configurable as `reflection.p50_window`).

```python
def is_duration_outlier(task, window=200) -> bool:
    peers = [t.duration for t in recent_successful(task.type, limit=window)
             if t.duration and t.duration > 0]
    if len(peers) < MIN_PEERS:          # MIN_PEERS = 10
        return False                     # not enough history -> no signal
    return task.duration > statistics.median(peers)
```

The task under reflection is **excluded** from its own peer set so it cannot shift the median that judges it.

### 2.2 Tag overlap with an existing cluster

A *cluster* is a set of existing KB entries grouped by their tag set. Overlap fires when the task's tags intersect a cluster's tags by at least `reflection.tag_overlap_min` (default `2` shared tags), or by a Jaccard similarity of `>= 0.4` when the cluster has more than 3 tags.

```python
def overlapping_clusters(task, kb_index) -> list[Cluster]:
    return [c for c in kb_index.clusters
            if jaccard(task.tags, c.tags) >= TAG_OVERLAP_MIN
            and len(task.tags & c.tags) >= TAG_OVERLAP_MIN]
```

The KB index is loaded once per process and invalidated on any promotion or entry edit.

### 2.3 No signal

If neither signal fires, the hook records `task.reflected_at`, increments the success counter, and returns. Nothing is written to staging.

---

## 3. Noise control: 1 candidate per 5 successful tasks

To prevent the staging file from filling with near-duplicate noise, at most **one** candidate entry is emitted per **5 successful tasks**.

```python
COUNTER_FILE = ".kb_reflection_counter.json"

def rate_limit_allows(state) -> bool:
    return state.successes_since_candidate >= CANDIDATE_EVERY  # CANDIDATE_EVERY = 5
```

Behaviour:

- The counter increments on every **successful** task, reflected or not.
- When a candidate is successfully appended to `kb_staging.jsonl`, the counter resets to `0`.
- When a task produces a signal but is blocked by the rate limit, the counter is **not** reset and the signal is *not* discarded: the task is marked `reflection_deferred=True` and its signals are carried forward into the next eligible reflection. If a deferred task's signals are still live at the next eligible slot, they are used for that candidate (combined via §4 dedup).
- The counter is written atomically (temp file + `os.replace`) and is process-safe under a file lock.

Config override: `reflection.candidate_every = 5` (default). Setting it to `1` disables thinning.

---

## 4. Extraction

The extractor pulls four fields from the task record plus its execution trace. Extraction is deterministic-where-possible and falls back to an LLM summariser only when the structured fields are absent.

| Field | Source | Fallback |
|---|---|---|
| `trigger_condition` | Task type + precondition tags + the state that made this task notable (e.g. duration outlier, cluster overlap) | Summarised from task title + trace |
| `action_taken` | Ordered list of steps/commands executed, normalised (secrets and paths redacted) | Summarised from trace |
| `outcome` | Terminal status, exit code, duration vs. P50, side effects | Terminal status only |
| `reusable_pattern` | The transferable rule inferred from the above, phrased as a conditional ("When X, do Y") | Null → entry flagged `needs_authoring` |

Redaction rules applied to every field before write: credential patterns, absolute home paths, and any value matching a configured secret key are replaced with `<redacted>`.

### Deduplication

Before appending, the candidate is compared against existing staging entries and live KB entries:

```python
def is_duplicate(candidate, existing) -> bool:
    return (normalize(candidate.trigger_condition) == normalize(e.trigger_condition)
            and jaccard(candidate.tags, e.tags) >= 0.6
            and e.status != "discarded")
```

If a duplicate is found, the existing entry's `seen_count` and `last_seen_at` are incremented instead of appending a new line. `seen_count` is a promotion signal (§6).

---

## 5. `kb_staging.jsonl`

Newline-delimited JSON, append-only. One object per line.

```json
{"id":"kb_cand_01HQ...","status":"candidate","created_at":"2024-05-14T09:12:44Z","task_id":"t_8842","task_type":"db.index_rebuild","signals":{"duration_outlier":true,"p50_ms":41000,"duration_ms":97000,"overlapping_clusters