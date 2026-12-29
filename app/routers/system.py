"""Cluster/system endpoints, OpenAI-compatible API and dashboard shell."""

import asyncio
import os
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from .. import database, ollama_client, openai_bridge, settings
from .. import deps

router = APIRouter()

_STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")


# ---------- /api/version ----------

@router.get("/api/version")
async def api_version(request: Request):
    """Aggregate /api/version from the preferred healthy node."""
    app = request.app
    nodes = sorted(
        [n for n in deps.nodes(app) if n.get("enabled") and n.get("online")],
        key=lambda n: (-int(n.get("priority", settings.get("DEFAULT_PRIORITY"))), n["id"]),
    )
    last_error = None
    for node in nodes:
        try:
            client = deps.client_for(app, node)
            ver = await asyncio.wait_for(
                ollama_client.version(client),
                timeout=int(node.get("check_timeout") or settings.get("CHECK_TIMEOUT_DEFAULT")),
            )
            return deps.json_response({"version": ver.get("version"), "node": node["name"], "node_id": node["id"]})
        except Exception as exc:
            last_error = str(exc)
    if last_error:
        raise HTTPException(status_code=503, detail=f"no healthy node: {last_error}")
    raise HTTPException(status_code=503, detail="no healthy node")


@router.get("/healthz")
async def healthz(request: Request):
    app = request.app
    try:
        await app.state.db.execute("SELECT 1")
        version = await database.get_schema_version(app.state.db)
        return {"status": "ok", "db": "ok", "schema_version": version,
                "nodes": len(deps.nodes(app))}
    except Exception as e:
        return {"status": "error", "error": str(e)}


# ---------- OpenAI-compatible API ----------

@router.get("/v1/models")
@router.get("/models")
async def openai_models(request: Request):
    app = request.app
    nodes = [n for n in deps.nodes(app) if n.get("enabled") and n.get("online")]
    overrides = await database.get_model_overrides(deps.read_db(app))
    data = []
    for node in nodes:
        for m in (app.state.catalog.get(node["id"]) or []):
            name = m["name"]
            data.append({
                "id": name, "object": "model", "created": int(time.time()),
                "owned_by": "ollabrain", "kind": overrides.get(name, m.get("kind", "chat")),
            })
    # dedupe by id
    seen = {}
    for d in data:
        seen[d["id"]] = d
    return deps.json_response({"object": "list", "data": list(seen.values())})


@router.post("/v1/chat/completions")
@router.post("/chat/completions")
async def openai_chat(request: Request):
    return await openai_bridge.openai_chat(request)


@router.get("/", include_in_schema=False)
async def ui_root():
    return FileResponse(os.path.join(_STATIC_DIR, "index.html"))


@router.head("/", include_in_schema=False)
async def ui_root_head():
    # Newer Ollama CLIs probe HEAD / before calling /api/tags.
    return Response(status_code=200, media_type="text/html")
