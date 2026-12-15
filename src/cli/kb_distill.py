`kb distill` — candidate playbook promotion
--------------------------------------------

``kb distill [--since 7d] [--min-support 3]`` reads ``knowledge/base.jsonl``,
groups records by *task_type* plus ``prompt_hash``, and emits candidate
playbooks to ``knowledge/playbooks.md``.

Each playbook contains:

* the **trigger pattern** (task type + prompt hash),
* the **ordered tool sequence** observed for the group,
* the **average duration** across group members,
* the **average token cost**,
* the **success count**.

Playbooks whose support is at least ``--min-support`` (default: 3) **and** whose
success rate is 100% are promoted into ``knowledge/playbooks.md``; the rest are
written to ``knowledge/candidates.md`` for review.

``kb distill --apply`` injects the promoted playbooks into the system prompt for
their matching task types.

    kb distill [--since 7d] [--min-support 3]
    kb distill --apply