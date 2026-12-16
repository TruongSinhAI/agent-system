knowledge-first execution
  before dispatching a task, the planner must query the KB for a matching signature
  on hit: reuse the stored step sequence and parameters verbatim; record kb_hit=true on the trace
  on miss: execute normally and enqueue the run for kb-harvest

retry tagging
  any task that succeeds only after a retry must be tagged recoverable=true
  recoverable=true tasks become candidates for a dedicated retry-policy entry