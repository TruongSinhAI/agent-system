```yaml
# agents.yaml
# Agent type definitions.

agents:

  quality_eval:
    type: sampling
    description: >
      Scores completed tasks on a 1-5 rubric using the task trace plus the
      knowledge entry matched at execution time. Runs on a random sample of
      completed tasks, not on the full stream.

    trigger:
      event: task.completed
      sampling:
        method: random
        rate: 0.02          # 2% of completed tasks
        seed: null          # null = nondeterministic; set for reproducible runs
        min_per_day: 1      # guarantee at least one scored task per day
      excludes:
        - task.status == "aborted"
        - task.trace.empty == true

    inputs:
      - task_trace          # full execution trace: steps, tool calls, outputs, timings
      - knowledge_entry     # the entry matched during execution (id, body, version)
      - task.request        # original user request / acceptance criteria

    rubric:
      scale: [1, 2, 3, 4, 5]
      dimensions:
        - name: correctness
          weight: 0.5
          definition: >
            Whether the output satisfies the request and is factually and
            logically sound, with no contradictions against the matched
            knowledge entry.
        - name: completeness
          weight: 0.3
          definition: >
            Whether every part of the request was addressed, including
            constraints and edge cases, with nothing omitted or truncated.
        - name: efficiency
          weight: 0.2
          definition: >
            Whether the task was solved with a reasonable number of steps,
            tool calls, and tokens relative to the task's complexity.
      aggregation: weighted_mean
      rounding: 2

    output:
      path: quality/scores.jsonl
      append: true
      format: jsonl
      record:
        task_id: string
        timestamp: iso8601
        agent: "quality_eval"
        knowledge_entry_id: string
        knowledge_entry_version: string
        scores:
          correctness: int
          completeness: int
          efficiency: int
        weighted_score: float
        sampled: true
        rationale: string

    report:
      daily:
        metric: quality_index
        definition: rolling_mean(weighted_score, window_days=30)
        display:
          label: "Quality index"
          format: "0.00"
          note: >
            Reported separately from success rate. Success rate counts whether
            a task completed; the quality index scores how well completed
            tasks were executed on a 1-5 rubric.
        fallback: "insufficient sample (<3 scored tasks in window)"
```