When a knowledge cluster reaches 5 supporting entries with consistent tool sequence and zero retries, append it to `rules/active.md` as a preferred-pattern rule citing the entry IDs. When a rule is contradicted by 3 subsequent entries, move it to `rules/deprecated.md` rather than deleting it.

`kb audit` check: flag any rule with no supporting entries older than 30 days.