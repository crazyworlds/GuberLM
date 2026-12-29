import time
from . import settings

KNOW_CHAT_FAMILIES = (
    "llama", "qwen", "mistral", "mixtral", "gemma", "phi", "deepseek", "gpt",
    "granite", "coder", "math", "llava", "bakllava", "codegemma", "starcoder",
    "codellama", "tinyllama", "falcon", "solar", "dolphin", "neural-chat",
    "orca", "vicuna", "wizard", "yi", "gemma2", "qwen2", "qwen3", "llama3",
)

_SHOW_CACHE = {}  # (node_url, model) -> (kind, ts)


def classify(name, details=None):
    n = (name or "").lower()
    if "embed" in n or "nomic-embed" in n:
        return "embedding"
    if "-cloud" in n or n.endswith(":cloud") or ":cloud-" in n:
        return "cloud"
    if details and isinstance(details, dict):
        caps = details.get("capabilities") or []
        if "embedding" in [str(c).lower() for c in caps]:
            return "embedding"
    return "chat"


def _needs_show(name, details):
    if classify(name, details) != "chat":
        return False
    if isinstance(details, dict) and details.get("capabilities"):
        return False
    n = (name or "").lower()
    return not any(k in n for k in KNOW_CHAT_FAMILIES)


async def classify_with_show(node_url, name, details, show_fn, cache_ttl=None):
    """Classify with best-effort /api/show fallback for ambiguous models.

    A failed /api/show must never take a node offline; callers catch errors and
    this function degrades to the heuristic classification.
    """
    kind = classify(name, details)
    if kind != "chat" or not _needs_show(name, details):
        return kind
    if cache_ttl is None:
        cache_ttl = settings.get("MODEL_CLASSIFY_CACHE_TTL")
    now = time.time()
    key = (node_url, name)
    cached = _SHOW_CACHE.get(key)
    if cached and now - cached[1] < cache_ttl:
        return cached[0]
    try:
        info = await show_fn(name)
        caps = info.get("capabilities") if isinstance(info, dict) else None
        if caps:
            low = [str(c).lower() for c in caps]
            if "embedding" in low or "embeddings" in low:
                kind = "embedding"
            elif any(c in low for c in ("completion", "chat", "tools", "vision", "thinking")):
                kind = "chat"
    except Exception:
        pass
    _SHOW_CACHE[key] = (kind, now)
    return kind
