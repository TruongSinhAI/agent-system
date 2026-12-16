_WINDOW_UNITS = {"d": 1, "w": 7, "m": 30}

# Post-task distillation tunables (PostTaskDistiller).
ENTRY_SUFFIX = ".jsonl"
SHARD_BITS = 4                       # entries are sharded over 2**SHARD_BITS files
SKIP_HIT_COUNT = 20                  # heuristic gate: skip when hit_count > 20
SKIP_CONFIDENCE = 0.9                # heuristic gate: skip when confidence > 0.9
INDEX_MIN_TOKEN_LEN = 3
INDEX_MAX_TOKENS = 64
SIGNATURE_TOKENS = 6
DIGEST_LEN = 16

_WS_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[^a-z0-9_]+")


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest(payload: Any) -> str:
    """Stable short digest of arbitrary payloads (strings pass through)."""
    if not isinstance(payload, (str, bytes)):
        payload = json.dumps(payload, sort_keys=True, default=str)
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:DIGEST_LEN]


def normalize_task_text(text: str) -> str:
    """Lower-case, collapse whitespace -- the canonical form of a task text."""
    return _WS_RE.sub(" ", (text or "").strip().lower())


def _tokenize(text: str) -> List[str]:
    return [
        t
        for t in _TOKEN_RE.split(normalize_task_text(text))
        if len(t) >= INDEX_MIN_TOKEN_LEN
    ]


def _tool_sequence(result: Any) -> List[str]:
    seq = getattr(result, "tool_sequence", None) or []
    return [str(t) for t in seq]


def _task_text(task: Any) -> str:
    if isinstance(task, Mapping):
        return str(task.get("text") or task.get("intent") or task.get("prompt") or "")
    for attr in ("text",