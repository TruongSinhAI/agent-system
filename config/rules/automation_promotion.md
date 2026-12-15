# Knowledge Base Promotion & Demotion Rules

## 1. Promotion Rule

**Trigger:** A knowledge base entry satisfies both conditions:

- `occurrences >= 5` within a rolling **7-day window**
- `average_verification_score >= 85`

**Action:** Automatically generate a reusable template/skill file.

- **Path:** `templates/<task_type>.md`
- **Contents:**
  1. The modal step sequence (the dominant ordered step pattern observed across matching entries)
  2. Required inputs (parameters, fields, and preconditions collected from those entries)
  3. The best-scoring output example (the entry with the highest verification score)

**Registration:** Append/merge an entry for the template into `templates/index.json` with:

```json
{
  "id": "<task_type>",
  "path": "templates/<task_type>.md",
  "source_keys": ["<kb_key>", "..."],
  "occurrences_7d": 0,
  "average_score": 0,
  "promoted_at": "<ISO-8601>",
  "matches": 0,
  "last_matched_at": null,
  "status": "active"
}
```

## 2. Demotion Rule

**Trigger:** A template in `templates/index.json` meets either condition:

- `matches == 0` over a **30-day** window
- `average_score < 60`

**Action:** Move the template file to `templates/archive/` and update its index entry:

```json
{
  "status": "archived",
  "archived_at": "<ISO-8601>",
  "reason": "no_matches_30d" | "low_average_score"
}
```

Archived templates are excluded from selection until re-promoted by a new qualifying entry.

## 3. Weekly Digest

**Schedule:** Weekly.

**Path:** `logs/digests/`

**Contents:** A "promoted/demoted templates" digest listing, for the period:

- Templates promoted (id, task_type, occurrences, average score)
- Templates demoted (id, task_type, reason, last match date)
- Net change in active vs. archived template counts