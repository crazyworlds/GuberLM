"""Smart preflight filtering for multi-node model pulls."""

import re

from . import database, ollama_client, settings
from . import router as router_mod

GIB = 1024 ** 3


def __getattr__(name):
    # Backwards-compatible dynamic attributes (values may change at runtime).
    if name == "SMALL_PROFILE_MAX_BYTES":
        return int(settings.get("SMART_PULL_SMALL_PROFILE_GB") * GIB)
    if name == "OLD_MODEL_VERSION_TAGS":
        return tuple(settings.get("SMART_PULL_MODERN_TAGS"))
    if name == "LARGE_PARAM_B":
        return settings.get("SMART_PULL_LARGE_PARAM_B")
    if name == "OOM_PARAM_RATIO":
        return settings.get("SMART_PULL_OOM_PARAM_RATIO")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_PARAMS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b(?=$|[\s:_\-./])", re.IGNORECASE)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_version(text):
    if not text:
        return None
    m = _VERSION_RE.search(str(text))
    if not m:
        return None
    return tuple(int(x) for x in m.groups())


def min_required_version():
    return parse_version(settings.get("SMART_MIN_OLLAMA_VERSION"))


def parse_params_b(model_name):
    """Extract parameter count in billions from names like model:30b."""
    if not model_name:
        return None
    m = _PARAMS_RE.search(str(model_name))
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def _needs_modern_version(model_name):
    n = (model_name or "").lower()
    return any(tag in n for tag in settings.get("SMART_PULL_MODERN_TAGS"))


async def check_version(node, model, client=None):
    """Return (ok, reason_or_None) for the Ollama version requirement."""
    if not _needs_modern_version(model):
        return True, None
    temp_client = None
    if client is None:
        temp_client = ollama_client.make_client(node)
        client = temp_client
    try:
        info = await ollama_client.version(client)
    except Exception:
        return True, None  # unknown version: let the pull attempt decide
    finally:
        if temp_client is not None:
            try:
                await temp_client.aclose()
            except Exception:
                pass
    ver = parse_version((info or {}).get("version"))
    if ver is None:
        return True, None
    required = min_required_version()
    if required is not None and ver < required:
        return False, (
            "versione Ollama obsoleta "
            f"({'.'.join(map(str, ver))} < {'.'.join(map(str, required))})")
    return True, None


def _positive_int(value):
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return None


async def node_capacity_profile(db, node_id):
    """Observed capacity profile for a node from persisted telemetry only.

    Combines catalog/disk footprints, empirical VRAM peaks recorded in
    node_metrics (what the node has actually held in VRAM) and OOM history.
    No active probing and no extra load on the node.
    """
    rows = await database.get_node_models(db, node_id)
    sizes = []
    row_sizes = {}
    for r in rows:
        for field in ("size", "vram_bytes"):
            val = _positive_int(r.get(field))
            if val is not None:
                sizes.append(val)
        if r.get("model_name") is not None:
            row_sizes[r.get("model_name")] = max(
                [_positive_int(r.get(f)) or 0 for f in ("size", "vram_bytes")] or [0])
    max_known = max(sizes) if sizes else None

    # Empirical peaks from node_metrics: observed VRAM capacity of the node.
    try:
        metrics = await database.get_node_metrics(db, node_id) or {}
    except Exception:
        metrics = {}
    max_vram = _positive_int(metrics.get("max_vram_bytes"))
    max_loaded_vram = _positive_int(metrics.get("max_loaded_vram_bytes"))
    peaks = [v for v in (max_vram, max_loaded_vram) if v is not None]
    observed_vram = max(peaks) if peaks else None
    # Effective evidence of capacity: catalog footprint or empirical VRAM peak.
    effective_known = max(
        [v for v in (max_known, observed_vram) if v is not None] or [0]) or None

    oom_models = []
    try:
        stats = await database.get_routing_stats(db)
    except Exception:
        stats = []
    for st in stats:
        if st.get("node_id") != node_id:
            continue
        err = st.get("last_error") or ""
        if err and router_mod.is_oom_error(err):
            oom_models.append({
                "model": st.get("model_name"),
                "size": row_sizes.get(st.get("model_name"), 0) or None,
            })
    return {
        "max_known_bytes": max_known,
        "max_vram_bytes": max_vram,
        "max_vram_model": metrics.get("max_vram_model"),
        "max_loaded_vram_bytes": max_loaded_vram,
        "observed_vram_bytes": observed_vram,
        "effective_known_bytes": effective_known,
        "oom_models": oom_models,
    }


async def cluster_model_size(db, model):
    """Largest known footprint for a model name across all node catalogs."""
    try:
        rows = await database.get_node_models(db)
    except Exception:
        return None
    sizes = []
    for r in rows:
        if r.get("model_name") != model:
            continue
        for field in ("size", "vram_bytes"):
            val = _positive_int(r.get(field))
            if val is not None:
                sizes.append(val)
    return max(sizes) if sizes else None


def capacity_summary(profile):
    """Human-readable summary of the observed capacity profile (for reports)."""
    profile = profile or {}
    parts = []
    max_known = profile.get("max_known_bytes")
    if max_known is not None:
        parts.append(f"max noto {max_known / GIB:.1f} GB")
    observed = profile.get("observed_vram_bytes")
    if observed is not None:
        parts.append(f"VRAM osservata {observed / GIB:.1f} GB")
    oom_names = sorted({
        str(it.get("model")) for it in (profile.get("oom_models") or [])
        if it.get("model")
    })
    if oom_names:
        shown = ", ".join(oom_names[:3])
        if len(oom_names) > 3:
            shown += f" (+{len(oom_names) - 3})"
        parts.append(f"OOM storico: {shown}")
    return ", ".join(parts) or None


async def check_capacity(db, node, model, profile=None):
    """Return (ok, reason_or_None) based on observed sizes and OOM history."""
    small_profile_max_bytes = int(settings.get("SMART_PULL_SMALL_PROFILE_GB") * GIB)
    large_param_b = settings.get("SMART_PULL_LARGE_PARAM_B")
    oom_param_ratio = settings.get("SMART_PULL_OOM_PARAM_RATIO")
    target_params = parse_params_b(model)
    if profile is None:
        profile = await node_capacity_profile(db, node["id"])
    max_known = profile.get("max_known_bytes")
    observed_vram = profile.get("observed_vram_bytes")
    effective_known = profile.get("effective_known_bytes")
    oom_models = profile.get("oom_models") or []

    # Already OOM on a similar or smaller model.
    if oom_models:
        if target_params is not None:
            for item in oom_models:
                oom_model = item.get("model") or ""
                oom_params = parse_params_b(oom_model)
                if oom_params is not None and target_params >= oom_params * oom_param_ratio:
                    return False, (
                        "capacità/VRAM stimata insufficiente "
                        f"(OOM precedente su {oom_model})")
                if oom_params is None and target_params >= large_param_b:
                    return False, (
                        "capacità/VRAM stimata insufficiente "
                        f"(OOM precedente su {oom_model})")
        elif any((it.get("model") or "") == model for it in oom_models):
            return False, "capacità/VRAM stimata insufficiente (OOM precedente sul modello)"

        # Size-based check using the target footprint known from other nodes.
        target_size = await cluster_model_size(db, model)
        if target_size is not None:
            for item in oom_models:
                oom_size = item.get("size")
                if oom_size and target_size >= oom_size * oom_param_ratio:
                    return False, (
                        "capacità/VRAM stimata insufficiente "
                        f"(OOM precedente su {item.get('model')})")

    # Clearly small node profile trying to pull a large model (27B/30B/35B/70B+).
    # Count the empirical VRAM peak as evidence of capacity: a node that already
    # held a large model in VRAM is not a small node even if its catalog lists
    # only small models.
    if (effective_known is not None and effective_known <= small_profile_max_bytes
            and target_params is not None and target_params >= large_param_b):
        details = []
        if max_known is not None:
            details.append(f"max noto {max_known / GIB:.1f} GB")
        if observed_vram is not None:
            details.append(f"VRAM osservata {observed_vram / GIB:.1f} GB")
        details.append(f"modello ~{target_params:g}B")
        return False, (
            "capacità/VRAM stimata insufficiente "
            f"({', '.join(details)})")
    return True, None


async def smart_filter_node(state, db, node, model):
    """Return (allowed, reason, capacity_summary).

    Checks version and capacity; the capacity summary exposes the persisted
    evidence (known sizes, observed VRAM peaks, OOM history) in pull reports.
    """
    ok, reason = await check_version(node, model, client=state.clients.get(node["id"]))
    profile = await node_capacity_profile(db, node["id"])
    summary = capacity_summary(profile)
    if not ok:
        return False, reason, summary
    allowed, reason = await check_capacity(db, node, model, profile=profile)
    return allowed, reason, summary
