"""Model catalog, lifecycle (pull/delete/unload) and kind overrides."""

import asyncio
import json
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .. import database, node_metrics, ollama_client, smart_pull, settings
from .. import deps
from .. import router as router_mod

router = APIRouter()

# Ollama emits a progress line for every chunk transferred. Forwarding all of
# them floods the SSE stream and the browser during large pulls, so keep only
# the latest progress line per node at this interval (status transitions are
# still emitted immediately).
PULL_PROGRESS_MIN_INTERVAL = 0.5


# ---------- /api/tags ----------

@router.get("/api/tags")
async def api_tags(request: Request):
    """Aggregate catalog across online nodes, with kind + nodes per model."""
    app = request.app
    nodes = [n for n in deps.nodes(app) if n.get("enabled") and n.get("online")]
    overrides = await database.get_model_overrides(deps.read_db(app))
    loaded_map = {n["id"]: set(app.state.ps.get(n["id"], []) or []) for n in nodes}

    by_model = {}
    for node in nodes:
        nid = node["id"]
        loaded = loaded_map[nid]
        for m in (app.state.catalog.get(nid) or []):
            name = m["name"]
            kind = overrides.get(name, m.get("kind", "chat"))
            node_ref = {
                "id": nid,
                "name": node["name"],
                "priority": int(node.get("priority", settings.get("DEFAULT_PRIORITY"))),
                "loaded": name in loaded,
            }
            entry = by_model.get(name)
            if entry is None:
                by_model[name] = {
                    "name": name,
                    "model": name,
                    "kind": kind,
                    "size": m.get("size"),
                    "digest": deps.model_digest(m),
                    "modified_at": deps.model_modified_at(m),
                    "details": deps.parse_details(m.get("details_json")),
                    "nodes": [node_ref],
                    "_best": node_ref,
                }
            else:
                if not any(n["id"] == nid for n in entry["nodes"]):
                    entry["nodes"].append(node_ref)
                # representative metadata: loaded node, then higher priority, then lower id
                def rank(r):
                    return (0 if r["loaded"] else 1, -int(r["priority"]), int(r["id"]))
                if rank(node_ref) < rank(entry["_best"]):
                    entry["_best"] = node_ref
                    entry["kind"] = kind
                    entry["size"] = m.get("size", entry["size"])
                    entry["digest"] = deps.model_digest(m)
                    entry["modified_at"] = deps.model_modified_at(m)
                    entry["details"] = deps.parse_details(m.get("details_json"))

    models = []
    for name, entry in by_model.items():
        models.append({k: v for k, v in entry.items() if not k.startswith("_")})
    models.sort(key=lambda m: m["name"])
    return deps.json_response({"models": models})


# ---------- /api/ps ----------

@router.get("/api/ps")
async def api_ps(request: Request):
    """Aggregate loaded models, one entry per (model, node) with a node field."""
    app = request.app
    entries = []
    nodes = [n for n in deps.nodes(app) if n.get("enabled")]
    ps_info_all = getattr(app.state, "ps_info", {}) or {}
    for node in nodes:
        node_id = node["id"]
        node_info = ps_info_all.get(node_id) or {}
        for name in (app.state.ps.get(node_id) or []):
            cat = None
            for m in (app.state.catalog.get(node_id) or []):
                if m["name"] == name:
                    cat = m
                    break
            info = node_info.get(name) or {}
            size = info.get("size") or (cat or {}).get("size")
            size_vram = info.get("size_vram")
            if size_vram is None:
                size_vram = node_metrics.ps_vram_bytes(info) if info else size
            details = info.get("details")
            if not isinstance(details, dict):
                details = deps.parse_details((cat or {}).get("details_json"))
            digest_src = {"name": name, "digest": info.get("digest") or (cat or {}).get("digest")}
            entries.append({
                "model": name,
                "name": name,
                "node": node["name"],
                "node_id": node_id,
                "size": size,
                "size_vram": size_vram,
                "digest": deps.model_digest(digest_src),
                "expires_at": info.get("expires_at"),
                "details": details,
                "loaded": True,
                "online": bool(node.get("online")),
            })
    entries.sort(key=lambda e: (e["node"], e["model"]))
    return deps.json_response({"models": entries})


# ---------- /api/show ----------

@router.post("/api/show")
async def api_show(request: Request):
    """Proxy Ollama /api/show (needed by the CLI before `ollama run`)."""
    app = request.app
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail={"error": "invalid JSON body"})
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail={"error": "invalid JSON body"})
    model = body.get("model") or body.get("name")
    if not model or not isinstance(model, str):
        raise HTTPException(status_code=400, detail={"error": "model required"})

    # Older Ollama servers only read "name", newer clients send both: forward both.
    payload = dict(body)
    payload["model"] = model
    payload["name"] = model

    online = [n for n in deps.nodes(app) if n.get("enabled") and n.get("online")]
    if not online:
        raise HTTPException(status_code=503, detail={"error": "no healthy node"})

    candidates = router_mod.build_candidates(
        app.state.router, app.state, model, include_cooled=True)
    last_error = None
    last_status = 404
    for cand in candidates:
        node = cand["node"]
        client = deps.client_for(app, node)
        timeout = int(node.get("check_timeout") or settings.get("CHECK_TIMEOUT_DEFAULT"))
        try:
            info = await asyncio.wait_for(
                ollama_client.show(client, payload, timeout=timeout),
                timeout=timeout + 1,
            )
            return deps.json_response(info)
        except Exception as exc:
            last_error = ollama_client.describe_error(exc)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 404:
                last_status = 404
            elif isinstance(exc, asyncio.TimeoutError):
                last_status = 504
            else:
                last_status = 502
    if last_error and last_status != 404:
        raise HTTPException(status_code=last_status, detail={"error": last_error})
    raise HTTPException(status_code=404, detail={"error": f"model '{model}' not found"})


# ---------- model kind override ----------

@router.post("/api/models/override")
@router.patch("/api/models/override")
@router.post("/api/models/kind")
@router.patch("/api/models/kind")
async def api_model_override(request: Request):
    app = request.app
    body = await request.json()
    model = body.get("model") or body.get("name")
    kind = (body.get("kind") or "").lower()
    if not model or kind not in ("chat", "embedding", "cloud"):
        raise HTTPException(
            status_code=400, detail="model and kind (chat|embedding|cloud) required")
    await database.set_model_kind_override(app.state.db, model, kind)
    for models in (app.state.catalog or {}).values():
        for m in models:
            if m.get("name") == model:
                m["kind"] = kind
    return deps.json_response({"model": model, "kind": kind})


# ---------- model lifecycle: pull / delete / unload ----------

def _select_pull_nodes(app, model, nodes, force):
    """Default: all online nodes lacking the model."""
    out = []
    for n in nodes:
        if model in deps.catalog_names(app, n["id"]) and not force:
            continue
        out.append(n)
    return out


@router.post("/api/models/pull")
async def api_models_pull(request: Request):
    app = request.app
    body = await request.json()
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="model required")
    all_nodes = bool(body.get("all_nodes", False))
    force = bool(body.get("force", False))
    force_all = bool(body.get("force_all", False))
    smart_filter = bool(body.get("smart_filter", True)) and not force_all
    if force_all:
        all_nodes = True
        force = True
    explicit = body.get("nodes")

    online = [n for n in deps.nodes(app) if n.get("enabled") and n.get("online")]
    if explicit:
        targets = [n for n in online if str(n["id"]) in [str(x) for x in explicit] or n["name"] in explicit]
    elif all_nodes:
        targets = list(online)
    else:
        targets = _select_pull_nodes(app, model, online, force)
    if not targets:
        return deps.json_response({
            "model": model, "nodes": [], "results": [],
            "summary": {"ok": 0, "fail": 0, "skipped": 0,
                        "per_node": [], "skipped_nodes": []},
        })

    sem = asyncio.Semaphore(settings.get("PULL_CONCURRENCY"))
    queue = asyncio.Queue()
    results = {"ok": 0, "fail": 0, "skipped": 0, "per_node": [], "skipped_nodes": []}
    done = {"n": 0}

    async def mark_done():
        done["n"] += 1
        if done["n"] >= len(targets):
            await queue.put({"event": "end", "summary": results})

    async def pull_node(node):
        node_id = node["id"]
        capacity = None
        async with sem:
            if smart_filter:
                try:
                    allowed, reason, capacity = await smart_pull.smart_filter_node(
                        app.state, app.state.db, node, model)
                except Exception:
                    allowed, reason, capacity = True, None, None
                if not allowed:
                    results["skipped"] += 1
                    skipped_entry = {
                        "node": node["name"], "node_id": node_id, "reason": reason,
                    }
                    if capacity:
                        skipped_entry["capacity"] = capacity
                    results["skipped_nodes"].append(skipped_entry)
                    per_entry = {
                        "node": node["name"], "node_id": node_id, "ok": False,
                        "status": "skipped", "reason": reason,
                    }
                    if capacity:
                        per_entry["capacity"] = capacity
                    results["per_node"].append(per_entry)
                    event = {
                        "event": "progress", "node": node["name"], "node_id": node_id,
                        "status": "skipped", "model": model, "reason": reason,
                    }
                    if capacity:
                        event["capacity"] = capacity
                    await queue.put(event)
                    await mark_done()
                    return
            starting_event = {"event": "progress", "node": node["name"], "node_id": node_id,
                              "status": "starting", "model": model}
            if capacity:
                starting_event["capacity"] = capacity
            await queue.put(starting_event)
            client = deps.client_for(app, node)
            try:
                last_key = None
                last_emit = 0.0
                async for line in ollama_client.pull_lines(client, model):
                    status = line.get("status") or "progress"
                    if line.get("error"):
                        raise RuntimeError(line["error"])
                    key = (status, line.get("digest"))
                    now = time.monotonic()
                    if key == last_key and now - last_emit < PULL_PROGRESS_MIN_INTERVAL:
                        continue
                    last_key = key
                    last_emit = now
                    await queue.put({"event": "progress", "node": node["name"], "node_id": node_id,
                                     "status": status, "model": model,
                                     "completed": line.get("completed"), "total": line.get("total"),
                                     "digest": line.get("digest")})
                results["ok"] += 1
                done_entry = {
                    "node": node["name"], "node_id": node_id, "ok": True,
                    "status": "completed",
                }
                if capacity:
                    done_entry["capacity"] = capacity
                results["per_node"].append(done_entry)
                await queue.put({"event": "progress", "node": node["name"], "node_id": node_id,
                                 "status": "success", "model": model})
            except Exception as exc:
                results["fail"] += 1
                fail_entry = {
                    "node": node["name"], "node_id": node_id, "ok": False,
                    "status": "failed", "error": str(exc),
                }
                if capacity:
                    fail_entry["capacity"] = capacity
                results["per_node"].append(fail_entry)
                await queue.put({"event": "progress", "node": node["name"], "node_id": node_id,
                                 "status": "error", "model": model, "error": str(exc)})
            finally:
                await mark_done()

    for node in targets:
        asyncio.create_task(pull_node(node))

    async def stream():
        try:
            while True:
                item = await queue.get()
                yield f"event: {item['event']}\ndata: {json.dumps(item)}\n\n"
                if item["event"] == "end":
                    break
        except asyncio.CancelledError:
            return

    return StreamingResponse(stream(), media_type="text/event-stream")


@router.post("/api/models/delete")
async def api_models_delete(request: Request):
    app = request.app
    body = await request.json()
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="model required")
    all_nodes = body.get("all_nodes", False)
    explicit = body.get("nodes")

    online = [n for n in deps.nodes(app) if n.get("enabled") and n.get("online")]
    if explicit:
        targets = [n for n in online if str(n["id"]) in [str(x) for x in explicit] or n["name"] in explicit]
    elif all_nodes:
        targets = list(online)
    else:
        targets = [n for n in online if model in deps.catalog_names(app, n["id"])]

    results = []
    for node in targets:
        node_id = node["id"]
        client = deps.client_for(app, node)
        try:
            await asyncio.wait_for(
                ollama_client.delete(client, model),
                timeout=int(node.get("check_timeout") or settings.get("CHECK_TIMEOUT_DEFAULT")),
            )
            results.append({"node": node["name"], "node_id": node_id, "ok": True})
        except Exception as exc:
            results.append({"node": node["name"], "node_id": node_id, "ok": False, "error": str(exc)})
    await app.state.worker.refresh_catalogs()
    return deps.json_response({"model": model, "results": results})


@router.post("/api/models/unload")
async def api_models_unload(request: Request):
    app = request.app
    body = await request.json()
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail="model required")
    all_nodes = body.get("all_nodes", False)
    explicit = body.get("nodes")

    online = [n for n in deps.nodes(app) if n.get("enabled") and n.get("online")]
    if explicit:
        targets = [n for n in online if str(n["id"]) in [str(x) for x in explicit] or n["name"] in explicit]
    elif all_nodes:
        targets = list(online)
    else:
        targets = [n for n in online if model in (app.state.ps.get(n["id"], []) or [])]

    results = []
    for node in targets:
        node_id = node["id"]
        client = deps.client_for(app, node)
        try:
            await asyncio.wait_for(
                ollama_client.generate(
                    client, {"model": model, "prompt": "", "keep_alive": 0, "stream": False}
                ),
                timeout=int(node.get("check_timeout") or settings.get("CHECK_TIMEOUT_DEFAULT")),
            )
            results.append({"node": node["name"], "node_id": node_id, "ok": True})
        except Exception:
            # generate may 404 for embedding-only models; fall back to chat probe
            try:
                await asyncio.wait_for(
                    ollama_client.chat(
                        client, {"model": model, "messages": [], "keep_alive": 0, "stream": False}
                    ),
                    timeout=int(node.get("check_timeout") or settings.get("CHECK_TIMEOUT_DEFAULT")),
                )
                results.append({"node": node["name"], "node_id": node_id, "ok": True})
            except Exception as exc2:
                results.append({"node": node["name"], "node_id": node_id, "ok": False, "error": str(exc2)})
    await app.state.worker.refresh_catalogs()
    return deps.json_response({"model": model, "results": results})
