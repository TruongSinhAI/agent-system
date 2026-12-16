panels:
  - id: throughput_trend
    type: ThroughputTrend
    title: Throughput Trend
    position: 1
    source:
      path: metrics/daily.jsonl
      format: jsonl
      append: true
    window:
      days: 30
      granularity: day
    series:
      - id: tasks_per_day
        kind: sparkline
        metric: tasks_completed
        aggregate: sum
        label: Tasks/day
      - id: outcome_stack
        kind: stacked_bar
        stack: outcome
        metrics:
          - metric: tasks_succeeded
            label: Success
          - metric: tasks_degraded
            label: Degraded
      - id: knowledge_base_growth
        kind: line
        label: Knowledge base growth
        metrics:
          - metric: kb_entries_added
            label: Entries added
          - metric: kb_entries_evicted
            label: Evicted
            sign: negative
    display:
      sparkline_height: 24
      bar_height: 96
      line_height: 96
      show_legend: true
      show_values_on_hover: true
    refresh:
      interval_seconds: 300