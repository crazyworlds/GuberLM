"""Shared helpers for API routers: app-state access and serialization."""

import asyncio
import hashlib
import json
import time
from datetime import datetime, timezone

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from . import database, ollama_client
from .url_utils import normalize_node_url


def nodes(app):
    return app.state.nodes or []


def read_db(app):
    """Pick a dedicated read-only connection for dashboard/read APIs."""
    pool = getattr(app.state, "read_dbs", None) or []
    if not pool:
        return app.state.db
    idx = int(getattr(app.state, "read_idx", 0) or 0)
    app.state.read_idx = (idx + 1) % len(pool)
    return pool[idx % len(pool)]


def node_by_id(app, node_id):
    for n in nodes(app):
        if n["id"] == node_id:
            return n
    return None


def catalog_names(app, node_id):
    return {m["name"] for m in (app.state.catalog or {}).get(node_id, []) or []}


def client_for(app, node):
    client = app.state.clients.get(node["id"])
    if client is None:
        client = ollama_client.make_client(node)
        app.state.clients[node["id"]] = client
    return client


async def rebuild_clients(app, retire_delay=60):
    """Recreate per-node HTTP clients after client-affecting settings change.

    New requests immediately use the new clients; old ones are closed after a
    grace period so in-flight (streaming) requests are not interrupted.
    """
    state = app.state
    old = dict(getattr(state, "clients", {}) or {})
    new = {}
    for node in list(getattr(state, "nodes", None) or []):
        try:
            new[node["id"]] = ollama_client.make_client(node)
        except Exception:
            continue
    state.clients = new
    old_clients = list(old.values())
    if not old_clients:
        return
    tasks = getattr(state, "retire_tasks", None)
    if tasks is None:
        tasks = set()
        state.retire_tasks = tasks

    async def _retire():
        try:
            await asyncio.sleep(retire_delay)
        finally:
            for client in old_clients:
                try:
                    await client.aclose()
                except Exception:
                    pass

    task = asyncio.create_task(_retire())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def node_lock(app):
    lock = getattr(app.state, "node_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        app.state.node_lock = lock
    return lock


def normalize_url_or_400(raw):
    try:
        return normalize_node_url(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def normalize_api_key(value):
    if value is None:
        return None
    key = str(value).strip()
    return key or None


def node_public(node):
    """Serialize a node without ever exposing its API key."""
    out = {k: v for k, v in node.items() if k != "api_key"}
    out["has_api_key"] = bool(node.get("api_key"))
    return out


async def existing_node_for_url(app, url):
    """Find an existing node by canonical URL, including legacy rows in memory."""
    try:
        canon = normalize_node_url(url)
    except ValueError:
        return None
    row = await database.get_node_by_url(app.state.db, canon)
    if row:
        return row
    for n in nodes(app):
        try:
            if normalize_node_url(n.get("url") or "") == canon:
                return n
        except Exception:
            continue
    return None


def duplicate_node_error(existing, canon):
    name = existing.get("name") if isinstance(existing, dict) else None
    suffix = f" as '{name}'" if name else ""
    return HTTPException(
        status_code=400,
        detail=f"duplicate url: node already configured{suffix} ({canon})",
    )


def json_response(payload, status_code=200):
    return JSONResponse(content=payload, status_code=status_code)


def parse_details(details_json):
    if not details_json:
        return {}
    try:
        return json.loads(details_json)
    except Exception:
        return {}


def model_digest(m):
    d = m.get("digest")
    if isinstance(d, str) and len(d) >= 12:
        return d
    name = str(m.get("name") or m.get("model") or "")
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def model_modified_at(m):
    v = m.get("modified_at")
    if isinstance(v, str) and v.strip():
        return v
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def quarantine_fields(router, node_id, now=None):
    now = time.time() if now is None else now
    until = router.node_quarantined_until(node_id) if router is not None else None
    return {
        "quarantined": bool(until),
        "quarantined_until": until,
        "quarantine_remaining_s": (max(0, int(round(until - now))) if until else None),
    }
