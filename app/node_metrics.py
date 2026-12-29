"""Aggregate observed model memory metrics per node (VRAM/RAM footprint)."""


def ps_vram_bytes(item):
    """VRAM bytes for an /api/ps entry; fall back to total size if absent."""
    if not isinstance(item, dict):
        return 0
    v = item.get("size_vram")
    if isinstance(v, (int, float)):
        return int(v)
    v = item.get("size_bytes")
    if isinstance(v, (int, float)):
        return int(v)
    v = item.get("size")
    if isinstance(v, (int, float)):
        return int(v)
    return 0


def summarize_node_memory(catalog_models=None, ps_models=None):
    """Compute current peaks from catalog + /api/ps for one node refresh.

    Returns keyword arguments suitable for database.record_node_metrics.
    - max_model_size_bytes: largest model footprint (size) seen on disk/ps.
    - max_vram_bytes: largest single-model VRAM footprint (size_vram).
    - max_loaded_vram_bytes: peak sum of VRAM across models loaded right now.
    - max_loaded_ram_bytes: peak sum of (size - size_vram) loaded models.
    """
    catalog_models = catalog_models or []
    ps_models = ps_models or []
    catalog_sizes = {}
    max_model_size = 0
    max_model_name = None
    for m in catalog_models:
        if not isinstance(m, dict):
            continue
        name = m.get("name")
        size = m.get("size")
        if isinstance(size, (int, float)) and size > 0:
            size = int(size)
            if name:
                catalog_sizes[name] = size
            if size > max_model_size:
                max_model_size = size
                max_model_name = name

    max_vram = 0
    max_vram_name = None
    loaded_vram = 0
    loaded_ram = 0
    for m in ps_models:
        if not isinstance(m, dict):
            continue
        name = m.get("name")
        size = m.get("size")
        if not isinstance(size, (int, float)) or size <= 0:
            size = m.get("size_bytes")
        if not isinstance(size, (int, float)) or size <= 0:
            size = catalog_sizes.get(name, 0)
        size = int(size or 0)
        vram = ps_vram_bytes(m)
        if not vram and size:
            vram = size
        if size > max_model_size:
            max_model_size = size
            max_model_name = name
        if vram > max_vram:
            max_vram = vram
            max_vram_name = name
        loaded_vram += vram
        loaded_ram += max(0, size - vram)

    return {
        "max_vram_bytes": max_vram or None,
        "max_vram_model": max_vram_name,
        "max_model_size_bytes": max_model_size or None,
        "max_model_size_model": max_model_name,
        "max_loaded_vram_bytes": loaded_vram or None,
        "max_loaded_ram_bytes": loaded_ram or None,
    }
