# Recipes CLI

Command-line interface for the recipe store: inspect, curate, and match reusable execution plans.

## Commands

### `recipes list`
List all recipes in the store.

```
recipes list [--tag <tag>] [--status active|retired|all] [--limit <n>]
```

Output columns: `id`, `name`, `trigger_pattern`, `source_task`, `success_rate`, `uses`, `status`, `updated_at`.

### `recipes show <id>`
Print the full definition of one recipe.

```
recipes show <id> [--json]
```

Outputs the recipe's `trigger_pattern`, step list, constraints, provenance (originating trace id), embedding vector hash, and promotion history.

### `recipes promote <task_id>`
Manually promote a single successful trace into a recipe for human curation.

```
recipes promote <task_id> [--name <name>] [--trigger <pattern>] [--tag <tag>...] [--dry-run]
```

- Requires the trace to have terminated in a success state; otherwise exits non-zero with the failure reason.
- Extracts the trace's action sequence as candidate steps and its goal statement as the default `trigger_pattern`.
- Creates the recipe in `pending_curation` status; it is not eligible for auto-injection until a human approves it via `recipes list`/curation review.
- `--dry-run` prints the proposed recipe without writing it.

### `recipes retire <id>`
Retire a recipe so it is no longer offered for matching or injection.

```
recipes retire <id> [--reason <text>]
```

Retired recipes are retained for audit and excluded from `recipes match` results unless `--status retired` is passed to `recipes list`.

### `recipes match --intent "<text>"`
Find applicable recipes for a natural-language intent.

```
recipes match --intent "<text>" [--top <n>] [--min-confidence <f>] [--json]
```

- Embeds `--intent` with the same encoder used for recipe `trigger_pattern` vectors and scores cosine similarity against every active recipe.
- Returns the top-3 applicable recipes with confidence scores, highest first.
- Default `--top` is 3; `--min-confidence` defaults to `0.0`.

## Executor integration

The executor calls `recipes match` before composing a prompt. When the top match has confidence **> 0.8**, that recipe is injected into the prompt as a **proven plan** block:

```
<proven_plan recipe_id="..." confidence="0.91">
  ... recipe steps, constraints, and trigger_pattern ...
</proven_plan>
```

If the top confidence is `0.8` or below, no block is injected and the executor falls back to its default planning path.