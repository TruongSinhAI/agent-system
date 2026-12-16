# Knowledge Base — Bootstrap Seed

Status: seeded (empty → populated)
Scope: task planning, environment constraints, decision recording

---

## 1. `glossary.md` — Task-Type Domain Glossary

Each entry declares a task signature and its expected I/O contract. The planner prepends the matched entry (or entries) verbatim to the prompt before generation.

### `extract`
- **Signature:** `extract(source, schema?)`
- **Input:** one or more documents/records; optional JSON schema describing target fields.
- **Output:** array of objects conforming to `schema`, or to the inferred schema when omitted.
- **Invariants:** no synthesis; values are copied or normalized only. Missing fields are `null`, never omitted.

### `transform`
- **Signature:** `transform(records, rules[])`
- **Input:** array of records; ordered list of deterministic rules.
- **Output:** array of records, same length as input.
- **Invariants:** rule order is significant; no rule may drop a record.

### `summarize`
- **Signature:** `summarize(source, {max_tokens, audience})`
- **Input:** source text; token budget; audience label (`technical` | `executive` | `general`).
- **Output:** prose, ≤ `max_tokens`.
- **Invariants:** must not introduce entities absent from `source`.

### `classify`
- **Signature:** `classify(items[], labels[])`
- **Input:** items and a closed label set.
- **Output:** one label per item plus a confidence float in `[0,1]`.
- **Invariants:** label must come from `labels[]`; no free-form labels.

### `generate`
- **Signature:** `generate(prompt, {constraints[], examples[]})`
- **Input:** prompt, hard constraints, optional few-shot examples.
- **Output:** artifact matching `constraints`.
- **Invariants:** constraints are binding; examples are illustrative only.

### `verify`
- **Signature:** `verify(artifact, checks[])`
- **Input:** artifact and a list of predicates.
- **Output:** `{pass: bool, failures: [{check, detail}]}`.
- **Invariants:** every check is reported; silent skips are invalid.

### `plan`
- **Signature:** `plan(goal, {budget, tools[]})`
- **Input:** goal, resource budget, available tools.
- **Output:** ordered step list; each step names a task type from this glossary.
- **Invariants:** every step's signature must resolve to a glossary entry.

### `retrieve`
- **Signature:** `retrieve(query, {top_k, corpus})`
- **Input:** query, result count, corpus identifier.
- **Output:** ranked snippets with source ids and scores.
- **Invariants:** scores are non-increasing; no duplicate source ids.

---

## 2. `known_limitations.md` — Environment Constraints and Rate Limits

### Context window
- Hard ceiling per request. Glossary prepends count against it; keep prepended glossary text under 15% of the window.
- Truncation is from the tail of the prompt, never the head.

### Rate limits
- Requests per minute: bounded per account; planner must space steps rather than fan out.
- Concurrent requests: limited; steps beyond the concurrency cap are queued, not dropped.
- Backoff: exponential, with jitter; retry only on transient failures.

### Determinism
- Sampling is non-deterministic by default. Tasks requiring reproducibility must fix a seed and temperature to `0`.
- Rule-based tasks (`transform`, `verify`) must not be routed through a generative model.

### Data constraints
- No network egress in the planning phase.
- Secrets are referenced by name, never inlined into prompts.
- Retrieved snippets are capped per request; overflow is paginated.

### Failure modes
- Schema mismatch on `extract` → halt and report; do not coerce.
- Empty retrieval → planner must re-query with a broadened term before failing.
- Budget exhaustion mid-plan → emit partial plan with the truncation point marked.

---

## 3. `decision_log.md` — Template

```markdown
# Decision Log

## DEC-YYYYMMDD-NN — <short title>
- **Date:** YYYY-MM-DD
- **Author:** <name/agent>
- **Task signature:** <glossary entry, e.g. `plan(goal, {budget, tools[]})`>
- **Context:** <what forced a decision>
- **Options considered:**
  1. <option> — <trade-off>
  2. <option> — <trade-off>
- **Decision:** <what was chosen>
- **Rationale:** <why, tied to constraints in known_limitations.md>
- **Consequences:** <positive, negative, neutral>
- **Revisit when:** <trigger condition>
- **Related:** <other DEC ids, glossary entries>
```

---

## 4. Planner Wiring

```
on_task(task):
  sig   = signature_of(task)
  match = glossary.lookup(sig)

  if match:
      prompt = prepend(prompt, render(match))     # I/O contract block
  else:
      log("unmatched signature", sig)             # do not block

  prompt = enforce_window(prompt, cap=0.15)
  return dispatch(prompt, budget=task.budget)
```

- Matching is exact on signature name, then fallback on declared arity.
- Multiple matches are concatenated in glossary order, deduplicated by entry name.
- Unmatched signatures are logged and the prompt is sent unmodified; the glossary is extended by hand, not auto-grown.