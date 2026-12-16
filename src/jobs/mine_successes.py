# Nightly Trajectory Mining → KB Candidate Pipeline

## Job: `kb-mine-nightly`

Clusters the day's successful trajectories by signature, emits `playbook` candidates, and logs a one-line summary.

### Signature

```
signature = (task_type, tool_call_sequence)
tool_call_sequence = tuple(step.tool for step in trajectory.steps)
```

### Rules

- Only trajectories with `status == "success"` and `retries == 0` are eligible.
- A signature with `occurrences >= 3` yields one candidate.
- `confidence = occurrences / total` where `total` is all eligible trajectories for that day.
- Candidate type is `playbook`, `source` is `success`.
- Candidates are appended to `knowledge/candidates.jsonl`.
- Auto-promotion to `knowledge/base.jsonl` happens only after a human runs `kb approve <id>`.
- Candidates unreviewed for 14 days are dropped.

### Implementation

```python
# kb/mine.py
import json, datetime as dt
from collections import Counter
from pathlib import Path

CANDIDATES = Path("knowledge/candidates.jsonl")
BASE = Path("knowledge/base.jsonl")
STALE_DAYS = 14
MIN_OCCURRENCES = 3

def signature(t):
    return (t["task_type"], tuple(s["tool"] for s in t["steps"]))

def mine(day_dir: Path, run_date: dt.date) -> None:
    trajectories = [json.loads(l) for l in (day_dir / "trajectories.jsonl").open()]
    eligible = [t for t in trajectories if t["status"] == "success" and t["retries"] == 0]
    total = len(eligible)

    counts = Counter(signature(t) for t in eligible)
    candidates, auto_eligible = [], 0

    for (task_type, seq), occ in counts.items():
        if occ < MIN_OCCURRENCES:
            continue
        cid = f"kb-{run_date:%Y%m%d}-{abs(hash((task_type, seq))) % 10**8:08d}"
        candidates.append({
            "id": cid,
            "type": "playbook",
            "source": "success",
            "task_type": task_type,
            "tool_call_sequence": list(seq),
            "occurrences": occ,
            "confidence": occ / total if total else 0.0,
            "created": run_date.isoformat(),
            "status": "candidate",
        })

    with CANDIDATES.open("a") as f:
        for c in candidates:
            f.write(json.dumps(c) + "\n")

    drop_stale()
    print(f"mined {len(counts)} signatures, {len(candidates)} candidates, {auto_eligible} auto-eligible")

def drop_stale() -> None:
    cutoff = dt.date.today() - dt.timedelta(days=STALE_DAYS)
    if not CANDIDATES.exists():
        return
    keep = []
    for line in CANDIDATES.open():
        c = json.loads(line)
        if c["status"] == "candidate" and dt.date.fromisoformat(c["created"]) < cutoff:
            continue
        keep.append(line)
    CANDIDATES.write_text("".join(keep))
```

### Promotion

```
kb approve <id>
```

Moves the candidate from `knowledge/candidates.jsonl` to `knowledge/base.jsonl` and sets `status: "approved"`. No candidate is promoted without this command.

### Summary line

```
mined N signatures, M candidates, K auto-eligible
```

Where `N` = distinct signatures seen, `M` = candidates emitted, `K` = candidates already meeting promotion criteria (currently 0; promotion is human-gated).