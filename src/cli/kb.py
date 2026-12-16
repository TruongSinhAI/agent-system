#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / list / promote / retire / stats /
prune / export / distill / query / ingest / harvest / consolidate).

The `kb` group exposes the subcommands used both by operators and by the
agent runtime, all over the entry tree in `kb/entries/`, one JSON file per
entry, plus the compact retrieval index in `kb/base.jsonl`:

    python -m src.cli kb search <query> [--k N]
        Semantic + signature match over the entry store. `<query>` is
        ranked against the indexed fields and, when an embedder is
        available, against entry embeddings; entries whose `signature`
        matches the query's trace signature are boosted. `--k N` caps the
        result set (default `TOP_K_DEFAULT`) and returns the hits highest
        score first, each with its `hit_count` and `signature`. This is
        backed by the same embedding/index path the agent runtime uses at
        run time, so operators and the agent share one retrieval
        implementation and cannot drift apart.

    python -m src.cli kb add --text "..." --tags a,b
        Manual entry. `--text "..."` is the rule body and `--tags a,b`
        takes the comma-separated tags to file it under. Writes one entry
        under `kb/entries/` with status `candidate`, hit count zero, and a
        freshly minted id.

    python -m src.cli kb stats
        Entry count, the top-20 entries by hit_count, and the stale
        entries (hit_count == 0 and age > 30d). The same census is
        rendered into the daily report.

    python -m src.cli kb prune --stale-days 30 --dry-run
        Drop stale entries. `--stale-days 30` is the age threshold and
        `--dry-run` prints the entries that would be removed and writes
        nothing; without it the removal is applied.

    python -m src.cli kb search <query> [--kind run_pattern|rule|fact]
                             [--limit N] [--json]
        Rank the store against `<query>` and return the top-N entries,
        highest score first, each line carrying its `hit_count` and
        `signature`. `--limit` (alias `--top-k`) caps the result set and
        defaults to `TOP_K_DEFAULT`; `--kind` restricts the ranking to one
        entry kind. Ranking is hybrid: a BM25 pass over the indexed fields
        (body, tags, signature, tools) blended with a cosine pass over
        entry embeddings when an embedder is available. Each hit is
        returned with its blended confidence score so the caller can see
        how strong the precedent is. This is the read path the task
        planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--kind run_pattern]
                             [--tools a,b] [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--kind` picks run_pattern|rule|fact, `--tools`
        and `--tags` take comma-separated lists, and `--source <task_id>`
        records the task the entry came from so provenance survives
        promotion. Entries added this way start as `candidate` with a
        zero hit count.

    python -m src.cli kb add --task-id <id> --tags a,b [--body '...']
        Promote a finished task result into curated knowledge by hand:
        `--task-id <id>` stamps the provenance of the task the result came
        from, `--tags a,b` takes the comma-separated tags to file it
        under, and `--body '...'` carries the rule text when it is not
        read from the task record. Writes one entry under `kb/entries/`
        with status `candidate`, hit count zero, and a freshly minted id.

    python -m src.cli kb add --type procedure --task-type <name> --body '...'
        Operator-shaped write path: `--type` is the entry kind

The `kb` group is registered on the root parser below, so it shows up in
`--help` alongside the other top-level commands:

    kb
      search <query> [-k N]
      promote <id> --confidence 0.9
      prune --below-seen 2 --older-than 30d
      stats

The four verbs are the operator-facing surface of the store:

    python -m src.cli kb search <query> [-k N]
        Print the top matching knowledge

The `kb` group is registered in `src/cli/__main__.py` alongside the other
top-level command groups, so it appears in the root `--help` next to them.
Its operator surface is:

    python -m src.cli kb add <text> [--tags a,b]
        Write one entry to the store. `<text>` is the rule body and
        `--tags a,b` takes the comma-separated tags to file it under. The
        entry lands under `kb/entries/` with status `candidate`, hit count
        zero, and a freshly minted id.

    python -m src.cli kb search <query> [--limit N]
        Rank the store against `<query>` and print the hits highest score
        first. Each line carries its rank, its blended score, and the full
        `action_sequence` of the entry, so the operator can inspect exactly
        what the system would have recalled for this query. `--limit N`
        caps the result set and defaults to `TOP_K_DEFAULT`.

    python -m src.cli kb list --tag X
        Enumerate the entries filed under `--tag X`, oldest first, one line
        per entry with its id, kind, status, hit count, and age.

    python -m src.cli kb prune --older-than 90d --unused
        Drop entries that no longer earn their place. `--older-than 90d`
        is the age threshold and `--unused` restricts the sweep to entries
        whose hit count is still zero; together they name the candidates,
        and the removal is applied unless `--dry-run` is passed.

    python -m src.cli kb export --json <path>
        Serialize the whole store to `<path>` as a JSON document, one
        object per entry with its id, kind, status, body, tags, signature,
        tools, hit count, and timestamps, so the knowledge base can be
        carried between machines or snapshotted before a sweep.

    python -m src.cli kb stats
        Print the store census: entry count, hit rate (fraction of entries
        with a non-zero hit count), average entry age, and the top tags by
        entry count. The same figures are rendered into the daily report.