"""Node management endpoints and YAML import/export."""

import asyncio
import json
import sqlite3
import time

import yaml
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from .. import database, model_catalog, node_metrics, ollama_client, settings, yaml_import
from .. import deps
from ..url_utils import normalize_node_url

router = APIRouter()


async def _validate_node(url, timeout=None, api_key=None, insecure_skip_verify=1):
    """Validate /api/version and /api/tags on a candidate node."""
    if timeout is None:
        timeout = settings.get("NODE_VALIDATE_TIMEOUT")
    tmp = ollama_client.make_client({
        "url": url, "insecure_skip_verify": insecure_skip_verify,
        "api_key": api_key})
    try:
        await asyncio.wait_for(ollama_client.version(tmp), timeout=timeout)
        tags = await asyncio.wait_for(ollama_client.tags(tmp), timeout=timeout)
        return tmp, tags
    except Exception as exc:
        try:
            await tmp.aclose()
        except Exception:
            pass
        raise HTTPException(
            status_code=400,
            detail=f"node not reachable: {url} ({ollama_client.describe_error(exc)})")


async def _seed_node(app, node, client):
    """Populate in-memory catalog + ps and persist to SQLite for a node."""
    node_id = node["id"]
    timeout = int(node.get("check_timeout") or settings.get("CHECK_TIMEOUT_DEFAULT"))
    try:
        tags = await asyncio.wait_for(ollama_client.tags(client), timeout=timeout)
    except Exception as exc:
        now = time.time()
        msg = ollama_client.describe_error(exc)[:500]
        node.update({
            "online": False, "last_status": "offline", "last_check": now,
            "last_error": msg,
        })
        try:
            await database.update_node(app.state.db, int(node_id), {
                "last_status": "offline", "last_check": now, "last_error": msg,
            })
        except Exception:
            pass
        app.state.catalog[node_id] = []
        app.state.ps[node_id] = []
        ps_info = getattr(app.state, "ps_info", None)
        if isinstance(ps_info, dict):
            ps_info[node_id] = {}
        return []
    models = []
    for m in tags.get("models", []) or []:
        details = m.get("details") or {}
        kind = await model_catalog.classify_with_show(
            node.get("url"), m.get("name"), details,
            lambda name, _c=client: ollama_client.show(_c, name))
        models.append({
            "name": m.get("name"),
            "kind": kind,
            "size": m.get("size"),
            "digest": m.get("digest"),
            "modified_at": m.get("modified_at"),
            "details_json": json.dumps(details),
        })
    app.state.catalog[node_id] = models

    try:
        ps = await asyncio.wait_for(ollama_client.ps(client), timeout=timeout)
    except Exception:
        ps = {"models": []}
    ps_models = ps.get("models", []) or []
    loaded = []
    info_map = {}
    for mm in ps_models:
        name = mm.get("name")
        if not name:
            continue
        loaded.append(name)
        info_map[name] = mm
    app.state.ps[node_id] = loaded
    if not isinstance(getattr(app.state, "ps_info", None), dict):
        app.state.ps_info = {}
    app.state.ps_info[node_id] = info_map
    try:
        summary = node_metrics.summarize_node_memory(models, ps_models)
    except Exception:
        summary = None
    async with database.write_transaction(app.state.db):
        await database.upsert_node_models(app.state.db, node_id, models)
        for name, mm in info_map.items():
            await database.set_model_loaded(
                app.state.db, node_id, name, 1, node_metrics.ps_vram_bytes(mm))
        if summary:
            try:
                await database.record_node_metrics(app.state.db, node_id, **summary)
            except Exception:
                pass
    return models


def _is_offline_node(node):
    if node.get("last_status") == "offline":
        return True
    return (node.get("online") is False
            and node.get("last_status") not in (None, "unknown"))


async def _delete_node_everywhere(app, node):
    """Delete a node from SQLite, memory, catalog, clients and router state."""
    node_id = node["id"]
    nid = int(node_id)
    await database.delete_node(app.state.db, nid)
    app.state.nodes = [n for n in deps.nodes(app) if n["id"] != node_id]
    app.state.catalog.pop(node_id, None)
    app.state.ps.pop(node_id, None)
    client = app.state.clients.pop(node_id, None)
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass
    routing = app.state.router
    routing.node_quarantine.pop(node_id, None)
    routing.node_cooldowns.pop(node_id, None)
    routing.node_cooldown_errors.pop(node_id, None)
    for store in (routing.cooldowns, routing.limits, routing.stats):
        for key in [k for k in list(store) if isinstance(k, tuple) and k and k[0] == node_id]:
            store.pop(key, None)


async def _remove_offline_nodes(app):
    removed = []
    for node in list(deps.nodes(app)):
        if not _is_offline_node(node):
            continue
        await _delete_node_everywhere(app, node)
        removed.append({"id": node["id"], "name": node.get("name"), "url": node.get("url")})
    return removed


async def _node_attempt_totals(app):
    rows = await database.get_routing_stats(app.state.db)
    totals = {}
    for r in rows:
        nid = r.get("node_id")
        s, f = totals.get(nid, (0, 0))
        totals[nid] = (s + int(r.get("successes") or 0),
                       f + int(r.get("failures") or 0))
    return totals


async def _zero_success_nodes(app):
    """Nodes with >= 3 failures and zero successes across all models."""
    totals = await _node_attempt_totals(app)
    out = []
    for node in list(deps.nodes(app)):
        s, f = totals.get(node["id"], (0, 0))
        if f >= settings.get("ZERO_SUCCESS_FAILURE_THRESHOLD") and s == 0:
            out.append((node, f, s))
    return out


async def _degrade_zero_success_nodes(app):
    degraded = []
    for node, failures, successes in await _zero_success_nodes(app):
        node_id = node["id"]
        await database.update_node(app.state.db, int(node_id), {"priority": 10})
        node["priority"] = 10
        degraded.append({
            "id": node_id, "name": node.get("name"), "url": node.get("url"),
            "priority": 10, "failures": failures, "successes": successes,
        })
    return degraded


async def _remove_zero_success_nodes(app):
    removed = []
    for node, failures, successes in await _zero_success_nodes(app):
        await _delete_node_everywhere(app, node)
        removed.append({
            "id": node["id"], "name": node.get("name"), "url": node.get("url"),
            "failures": failures, "successes": successes,
        })
    return removed


@router.get("/api/nodes")
async def api_list_nodes(request: Request):
    """List configured nodes with live status and catalog counts."""
    app = request.app
    out = []
    routing = app.state.router
    now = time.time()
    nodes = sorted(deps.nodes(app), key=lambda n: (-int(n.get("priority", settings.get("DEFAULT_PRIORITY"))), n["id"]))
    for n in nodes:
        nid = n["id"]
        models = app.state.catalog.get(nid, []) or []
        loaded = set(app.state.ps.get(nid, []) or [])
        out.append({
            **deps.quarantine_fields(routing, nid, now),
            "id": nid,
            "name": n["name"],
            "url": n["url"],
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "enabled": bool(n.get("enabled", 1)),
            "insecure_skip_verify": bool(n.get("insecure_skip_verify", 1)),
            "has_api_key": bool(n.get("api_key")),
            "check_interval": int(n.get("check_interval", settings.get("CHECK_INTERVAL_DEFAULT"))),
            "check_timeout": int(n.get("check_timeout", settings.get("CHECK_TIMEOUT_DEFAULT"))),
            "online": bool(n.get("online")),
            "last_status": n.get("last_status"),
            "last_check": n.get("last_check"),
            "latency_ms": n.get("latency_ms"),
            "last_error": n.get("last_error"),
            "model_count": len(models),
            "chat_count": sum(1 for m in models if m.get("kind") == "chat"),
            "loaded_count": sum(1 for m in models if m["name"] in loaded),
        })
    return deps.json_response({"nodes": out})


@router.post("/api/nodes")
async def api_create_node(request: Request):
    app = request.app
    body = await request.json()
    url = deps.normalize_url_or_400(body.get("url") or "")

    existing = await deps.existing_node_for_url(app, url)
    if existing:
        raise deps.duplicate_node_error(existing, url)

    api_key = deps.normalize_api_key(body.get("api_key"))
    insecure_skip_verify = int(body.get("insecure_skip_verify", 1))
    client, tags = await _validate_node(
        url, api_key=api_key, insecure_skip_verify=insecure_skip_verify)
    node = {
        "name": body.get("name") or url.split("//")[-1].split("/")[0],
        "url": url,
        "priority": int(body.get("priority", settings.get("DEFAULT_PRIORITY"))),
        "enabled": int(body.get("enabled", 1)),
        "insecure_skip_verify": insecure_skip_verify,
        "api_key": api_key,
        "check_interval": int(body.get("check_interval", settings.get("CHECK_INTERVAL_DEFAULT"))),
        "check_timeout": int(body.get("check_timeout", settings.get("CHECK_TIMEOUT_DEFAULT"))),
    }
    # Re-check under lock: two concurrent add requests could both pass the
    # early check while upstream validation was running.
    async with deps.node_lock(app):
        existing = await deps.existing_node_for_url(app, url)
        if existing:
            try:
                await client.aclose()
            except Exception:
                pass
            raise deps.duplicate_node_error(existing, url)
        try:
            node_id = await database.create_node(app.state.db, node)
        except sqlite3.IntegrityError:
            try:
                await client.aclose()
            except Exception:
                pass
            existing = await deps.existing_node_for_url(app, url)
            raise deps.duplicate_node_error(existing or {"name": None}, url)
        node["id"] = node_id
        node["last_status"] = "online"
        node["last_check"] = time.time()
        node["last_error"] = None
        node["latency_ms"] = None
        node["online"] = True
        app.state.nodes.append(node)
        app.state.clients[node_id] = client
        await _seed_node(app, node, client)
    return deps.json_response(deps.node_public(node), status_code=201)


@router.post("/api/nodes/remove-offline")
async def api_remove_offline_nodes(request: Request):
    removed = await _remove_offline_nodes(request.app)
    return deps.json_response({"removed": removed, "count": len(removed)})


@router.delete("/api/nodes/offline")
async def api_delete_offline_nodes(request: Request):
    removed = await _remove_offline_nodes(request.app)
    return deps.json_response({"removed": removed, "count": len(removed)})


@router.post("/api/nodes/degrade-zero")
async def api_degrade_zero_nodes(request: Request):
    degraded = await _degrade_zero_success_nodes(request.app)
    return deps.json_response({"degraded": degraded, "count": len(degraded)})


@router.post("/api/nodes/remove-zero")
async def api_remove_zero_nodes(request: Request):
    removed = await _remove_zero_success_nodes(request.app)
    return deps.json_response({"removed": removed, "count": len(removed)})


@router.delete("/api/nodes/zero")
async def api_delete_zero_nodes(request: Request):
    removed = await _remove_zero_success_nodes(request.app)
    return deps.json_response({"removed": removed, "count": len(removed)})


@router.patch("/api/nodes/{node_id}")
async def api_update_node(node_id: int, request: Request):
    app = request.app
    node = deps.node_by_id(app, int(node_id))
    if not node:
        raise HTTPException(status_code=404, detail="node not found")
    body = await request.json()
    fields = {}
    for key in ("name", "priority", "enabled", "insecure_skip_verify", "check_interval", "check_timeout"):
        if key in body:
            fields[key] = int(body[key]) if key in ("priority", "enabled", "insecure_skip_verify", "check_interval", "check_timeout") else body[key]
    new_url = body.get("url")
    if new_url is not None:
        new_url = deps.normalize_url_or_400(new_url)
    key_in_body = "api_key" in body
    new_api_key = deps.normalize_api_key(body.get("api_key")) if key_in_body else node.get("api_key")
    async with deps.node_lock(app):
        original_url = node["url"]
        current_url = deps.normalize_url_or_400(original_url)
        url_changed = new_url is not None and new_url != current_url
        key_changed = key_in_body and new_api_key != (node.get("api_key") or None)
        tls_changed = (
            "insecure_skip_verify" in fields
            and int(fields["insecure_skip_verify"]) != int(node.get("insecure_skip_verify", 1))
        )
        if url_changed:
            existing = await deps.existing_node_for_url(app, new_url)
            if existing and existing.get("id") != node["id"]:
                raise deps.duplicate_node_error(existing, new_url)
        if url_changed or key_changed:
            # Revalidate URL and/or credentials before persisting the change.
            vclient, _ = await _validate_node(
                new_url if url_changed else current_url,
                api_key=new_api_key,
                insecure_skip_verify=int(fields.get(
                    "insecure_skip_verify", node.get("insecure_skip_verify", 1))))
            try:
                await vclient.aclose()
            except Exception:
                pass
        if url_changed:
            node["url"] = new_url
            fields["url"] = new_url
        if key_changed:
            fields["api_key"] = new_api_key
        if tls_changed:
            node["insecure_skip_verify"] = int(fields["insecure_skip_verify"])
        if url_changed or key_changed or tls_changed:
            if key_changed:
                node["api_key"] = new_api_key
            old = app.state.clients.pop(node["id"], None)
            try:
                await old.aclose()
            except Exception:
                pass
            app.state.clients[node["id"]] = ollama_client.make_client(node)
        if fields:
            try:
                await database.update_node(app.state.db, int(node_id), fields)
            except sqlite3.IntegrityError:
                raise HTTPException(status_code=400, detail="duplicate url")
            node.update(fields)
    return deps.json_response(deps.node_public(node))


@router.delete("/api/nodes/{node_id}")
async def api_delete_node(node_id: int, request: Request):
    app = request.app
    node = deps.node_by_id(app, int(node_id))
    if not node:
        raise HTTPException(status_code=404, detail="node not found")
    await database.delete_node(app.state.db, int(node_id))
    app.state.nodes = [n for n in deps.nodes(app) if n["id"] != int(node_id)]
    app.state.catalog.pop(int(node_id), None)
    app.state.ps.pop(int(node_id), None)
    client = app.state.clients.pop(int(node_id), None)
    if client:
        try:
            await client.aclose()
        except Exception:
            pass
    app.state.router.clear_quarantine(int(node_id))
    return deps.json_response({"status": "removed", "id": int(node_id)})


@router.post("/api/nodes/{node_id}/refresh")
async def api_refresh_node(node_id: int, request: Request):
    app = request.app
    node = deps.node_by_id(app, int(node_id))
    if not node:
        raise HTTPException(status_code=404, detail="node not found")
    ok = await app.state.worker.check_node(node)
    await app.state.worker.refresh_catalogs()
    return deps.json_response({"id": int(node_id), "online": bool(node.get("online")), "checked": ok})


@router.delete("/api/nodes/{node_id}/quarantine")
async def api_clear_quarantine(node_id: int, request: Request):
    app = request.app
    node = deps.node_by_id(app, int(node_id))
    if not node:
        raise HTTPException(status_code=404, detail="node not found")
    app.state.router.clear_quarantine(int(node_id))
    try:
        await database.clear_node_quarantine(app.state.db, int(node_id))
    except Exception:
        pass
    return deps.json_response({"id": int(node_id), "quarantined": False})


# ---------- YAML import ----------

@router.post("/api/import/yaml")
async def api_import_yaml(request: Request):
    app = request.app
    raw = await request.body()
    if len(raw) > settings.get("MAX_YAML_IMPORT_BYTES"):
        raise HTTPException(status_code=400, detail="yaml too large")
    text = raw.decode("utf-8", errors="replace")
    # Accept either raw YAML or the UI's JSON wrapper {"yaml": "..."}.
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/json" in ctype:
        try:
            payload = json.loads(text)
        except Exception:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("yaml"), str):
            text = payload["yaml"]
    endpoints = yaml_import.parse_endpoints(text)
    if not endpoints:
        raise HTTPException(status_code=400, detail="no endpoints found")

    added, updated, skipped = [], [], []
    unique_endpoints = []
    seen_urls = set()
    for ep in endpoints:
        try:
            url = normalize_node_url(ep["url"])
        except ValueError as exc:
            skipped.append({"url": ep.get("url"), "error": str(exc)})
            continue
        ep = dict(ep, url=url)
        if url in seen_urls:
            skipped.append({"url": url, "error": "duplicate url in import"})
            continue
        seen_urls.add(url)
        unique_endpoints.append(ep)

    sem = asyncio.Semaphore(settings.get("IMPORT_CONCURRENCY"))

    async def process(ep):
        url = ep["url"]
        async with sem:
            existing = await deps.existing_node_for_url(app, url)
            if ep.get("api_key"):
                effective_key = deps.normalize_api_key(ep.get("api_key"))
            elif existing:
                effective_key = deps.normalize_api_key(existing.get("api_key"))
            else:
                effective_key = None
            insecure_skip_verify = int(ep.get("insecure_skip_verify", 1))
            try:
                client, tags = await _validate_node(
                    url, timeout=settings.get("IMPORT_VALIDATE_TIMEOUT"),
                    api_key=effective_key,
                    insecure_skip_verify=insecure_skip_verify)
            except Exception as exc:
                detail = getattr(exc, "detail", None) or str(exc)
                skipped.append({"url": url, "error": str(detail)})
                return
            node = {
                "name": ep.get("name") or url,
                "url": url,
                "priority": int(ep.get("priority", settings.get("DEFAULT_PRIORITY"))),
                "enabled": 1,
                "insecure_skip_verify": insecure_skip_verify,
                "api_key": effective_key,
                "check_interval": int(ep.get("check_interval", settings.get("CHECK_INTERVAL_DEFAULT"))),
                "check_timeout": int(ep.get("check_timeout", settings.get("CHECK_TIMEOUT_DEFAULT"))),
            }
            if existing:
                node_id = existing["id"]
                await database.update_node(app.state.db, node_id, node)
                n = deps.node_by_id(app, node_id)
                if n:
                    n.update(node)
                    n["online"] = True
                    n["last_status"] = "online"
                    n["last_check"] = time.time()
                node["id"] = node_id
                old = app.state.clients.pop(node_id, None)
                if old is not None:
                    try:
                        await old.aclose()
                    except Exception:
                        pass
                app.state.clients[node_id] = client
                await _seed_node(app, node, client)
                updated.append({"id": node_id, "url": url, "name": node["name"]})
            else:
                try:
                    node_id = await database.create_node(app.state.db, node)
                except sqlite3.IntegrityError:
                    try:
                        await client.aclose()
                    except Exception:
                        pass
                    skipped.append({"url": url, "error": "duplicate url"})
                    return
                node["id"] = node_id
                node["last_status"] = "online"
                node["last_check"] = time.time()
                node["online"] = True
                app.state.nodes.append(node)
                app.state.clients[node_id] = client
                await _seed_node(app, node, client)
                added.append({"id": node_id, "url": url, "name": node["name"]})

    await asyncio.gather(*[process(ep) for ep in unique_endpoints])

    valid = len(added) + len(updated)
    report = {
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "counts": {"added": len(added), "updated": len(updated), "skipped": len(skipped)},
    }
    if valid == 0:
        raise HTTPException(status_code=400, detail=report)
    return deps.json_response(report)


@router.get("/api/export/yaml")
async def api_export_yaml(request: Request, include_api_keys: bool = False):
    app = request.app
    nodes = sorted(deps.nodes(app), key=lambda n: (-int(n.get("priority", settings.get("DEFAULT_PRIORITY"))), n["id"]))
    endpoints = []
    for n in nodes:
        entry = {
            "url": n["url"],
            "name": n["name"],
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "insecure_skip_verify": bool(n.get("insecure_skip_verify", 1)),
            "check_interval": int(n.get("check_interval", settings.get("CHECK_INTERVAL_DEFAULT"))),
            "check_timeout": int(n.get("check_timeout", settings.get("CHECK_TIMEOUT_DEFAULT"))),
        }
        if include_api_keys and n.get("api_key"):
            entry["api_key"] = n["api_key"]
        endpoints.append(entry)
    payload = {"discovery": {"type": "static", "static": {"endpoints": endpoints}}}
    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    return Response(
        content=text,
        media_type="application/x-yaml",
        headers={"Content-Disposition": 'attachment; filename="guberlm-nodes.yaml"'},
    )
