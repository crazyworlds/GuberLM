import logging
import time
from . import ollama_client, settings

logger = logging.getLogger("guberlm.model_catalog")

KNOW_CHAT_FAMILIES = (
    "llama", "qwen", "mistral", "mixtral", "gemma", "phi", "deepseek", "gpt",
    "granite", "coder", "math", "llava", "bakllava", "codegemma", "starcoder",
    "codellama", "tinyllama", "falcon", "solar", "dolphin", "neural-chat",
    "orca", "vicuna", "wizard", "yi", "gemma2", "qwen2", "qwen3", "llama3",
)

_SHOW_CACHE = {}  # (node_url, model) -> (kind, ts)
_SHOW_FAIL = {}   # node_url -> ts of last failed /api/show (skip further calls)


def clear_show_failure(node_url):
    """Allow /api/show probes again, e.g. after a node comes back online."""
    if node_url:
        _SHOW_FAIL.pop(node_url, None)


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
    # A failing /api/show is a node-level problem: do not hammer the same
    # broken/unreachable node once per model until the backoff expires.
    fail_ttl = max(60.0, float(cache_ttl or 0))
    failed_at = _SHOW_FAIL.get(node_url)
    if failed_at is not None and now - failed_at < fail_ttl:
        _SHOW_CACHE[key] = (kind, now)
        return kind
    try:
        info = await show_fn(name)
        caps = info.get("capabilities") if isinstance(info, dict) else None
        if caps:
            low = [str(c).lower() for c in caps]
            if "embedding" in low or "embeddings" in low:
                kind = "embedding"
            elif any(c in low for c in ("completion", "chat", "tools", "vision", "thinking")):
                kind = "chat"
        _SHOW_FAIL.pop(node_url, None)
    except Exception as exc:
        _SHOW_FAIL[node_url] = now
        logger.warning(
            "node %s: /api/show failed, skipping classification probes for %ss: %s",
            node_url, int(fail_ttl), ollama_client.describe_error(exc))
    _SHOW_CACHE[key] = (kind, now)
    return kind
