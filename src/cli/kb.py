#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base over the JSON store maintained by
`seed_extractor.py`, accumulating the winning plans harvested from finished
tasks and making them available to the planner before it runs. Every
subcommand reads and writes that same JSON store and prints its result as a
compact table.

Command groups
--------------
kb add <category> "<content>" --trigger <regex>
    Insert a single entry by hand -- the path for knowledge that is worth
    keeping but never showed up as a harvested plan. `--category` groups the
    entry for filtered listing (`tooling`, `deploy`, `debugging`, ...), the
    positional content is the text that gets embedded and BM25-indexed, and
    `--trigger` records the regular expression that should fire retrieval for
    this entry so an exact-match hit can short-circuit the semantic pass.
    Confidence starts at the category default and is adjusted by promotion.

    kb add deploy "Roll forward, never roll back: ship a fix instead" \\
        --trigger '(?i)rollback|revert'

kb list [--category X] [--min-confidence 0.5]
    Dump entries as a table of id, category, confidence, last-used age, and a
    truncated preview. `--category` narrows to one bucket and
    `--min-confidence` hides entries the system has stopped trusting, which is
    the quickest way to audit what the planner is actually allowed to cite.

    kb list --category deploy --min-confidence 0.5

kb search "<query>" --top-k 5
    Hybrid retrieval over the store, the same path the planner uses. Candidates
    are recalled with BM25 over the keyword fields (content and trigger), then
    re-ranked by cosine similarity against a cached embedding of `content` so
    repeated queries do not re-embed the corpus. The reported score is
    `0.4 * bm25_norm + 0.6 * cosine`, i.e. lexical precision is kept as a
    minority signal while semantic similarity dominates. `--top-k` caps the
    result table.

    kb search "how do we handle a failed migration" --top-k 5

kb promote <id> / kb demote <id>
    Nudge an entry's confidence up or down after reviewing it. Promotion makes
    an entry more likely to survive the retrieval cut-off and to be cited;
    demotion sinks it toward the `--min-confidence` floor without deleting it,
    so a bad entry can be reversed. Both verbs print the entry's new
    confidence and are the manual counterpart to automatic reuse scoring.

    kb promote 4182
    kb demote 4182

kb seed --source <path|url|git>
    Bulk-import existing documentation -- docs trees, runbooks, READMEs --
    into the KB. Sources are split into overlapping chunks, embedded with the
    local embedding backend, and stored as entries whose signature is derived
    from the chunk's heading path, so retrieval can match on both wording and
    document structure. Re-seeding the same source is idempotent: chunk
    identity is content-addressed, so unchanged material replaces its previous
    entry instead of duplicating it.

    A `--source` value may be a filesystem path, an `http(s)` URL, or a git
    repository reference. The `--from-task-logs` flag additionally points the
    seeder at the system's own task logs, so historical successes are
    backfilled into the KB rather than only being collected forward from new
    runs; those harvested plans are indexed alongside imported documents and
    are weighted by how often they were reused.

    kb seed --source ./docs
    kb seed --source https://example.com/runbooks --from-task-logs
    kb seed --source git+https://example.com/repo.git#main

kb stats
    Print a compact summary of the store:

      * total entry count,
      * coverage % -- the share of recent task intents that matched at least
        one entry above the retrieval threshold,
      * the top 20 most reused entries,
      * stale entries -- those unused for more than 30 days.

    kb stats

kb gaps --limit 20
    List task-intent clusters that returned zero or near-zero KB matches, most
    frequent first. Each line reports the cluster's representative phrasing,
    the number of tasks that fell into it, and its best (but insufficient)
    match score, making it the shortest list of topics that still need to be
    written down -- either by seeding the right document or by promoting a
    plan from a finished task.

    kb gaps --limit 20

kb doctor
    Health check for the store, reporting entry count, stale entries (those
    whose `last_used` is more than 30 days old), duplicate clusters (pairs
    whose content embeddings exceed cosine 0.92 and should be merged or
    demoted), and the average confidence across all entries. It is also wired
    into the existing daily report, so KB health -- drift, duplication, and
    decaying confidence -- is visible every day without anyone remembering to
    run the command by hand.

    kb doctor

kb export --format json|markdown
    Serialize the store for backup, review, or hand-off. `json` emits the raw
    records including embeddings; `markdown` emits one section per signature
    with the stored winning plan rendered as text, suitable for committing
    into a repository as human-editable documentation.

    kb export --format markdown > KB.md

Planner integration
-------------------
The planner queries the knowledge base with the task statement before a task
executes and injects the top-matching stored winning plans into the system
prompt under a `prior art` section. The signatures that were actually cited
in the final response are recorded in the task's outcome record, so reuse is
scored against real use. Those outcome records are what `kb stats` reports
coverage and top entries on, what `kb gaps` clusters into uncovered intents,
what `seed_extractor.py` harvests, and what `kb doctor` measures staleness and
average confidence against.

Registration
------------
The `kb` group is registered in the main argparse entrypoint alongside the
existing command groups, so it is reachable as `kb <subcommand>` from the
same top-level parser, with `add`, `list`, `search`, `promote`, `demote`,
`doctor`, `seed`, `stats`, `gaps`, and `export` as its verbs. The default
output is a human-readable compact table; `--json` is accepted on every
subcommand for scripting.
"""