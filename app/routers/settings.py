"""Runtime configuration endpoints backed by SQLite app_settings."""

import time

from fastapi import APIRouter, HTTPException, Query, Request

from .. import database, deps, settings

router = APIRouter()

# Settings that alter httpx client construction (timeout, TLS, User-Agent).
_CLIENT_KEYS = {
    "USER_AGENT",
    "OLLAMA_TLS_VERIFY",
    "UPSTREAM_CONNECT_TIMEOUT",
    "UPSTREAM_READ_TIMEOUT",
    "UPSTREAM_WRITE_TIMEOUT",
    "UPSTREAM_POOL_TIMEOUT",
}

# Writer PRAGMAs that can be re-applied on the live connection.
_WRITER_PRAGMA_KEYS = {
    "SQLITE_SYNCHRONOUS",
    "SQLITE_BUSY_TIMEOUT_MS",
    "SQLITE_CACHE_SIZE_KB",
    "SQLITE_WAL_AUTOCHECKPOINT",
}


async def _apply_after_change(app, changed):
    changed_set = set(changed or [])
    if changed_set & _CLIENT_KEYS:
        await deps.rebuild_clients(app)
    if changed_set & _WRITER_PRAGMA_KEYS:
        try:
            await database.apply_runtime_pragmas(app.state.db)
        except Exception:
            pass
        if "SQLITE_BUSY_TIMEOUT_MS" in changed_set:
            for rdb in getattr(app.state, "read_dbs", []) or []:
                try:
                    await rdb.execute(
                        f"PRAGMA busy_timeout={int(settings.get('SQLITE_BUSY_TIMEOUT_MS'))}")
                except Exception:
                    pass
    if "LOG_LEVEL" in changed_set:
        settings.apply_log_level()
    worker = getattr(app.state, "worker", None)
    if worker is not None and hasattr(worker, "notify_settings_changed"):
        worker.notify_settings_changed()


def _payload(changed=None):
    payload = settings.describe_all()
    if changed is not None:
        payload["changed"] = list(changed)
        payload["restart_required"] = [
            key for key in changed if settings.requires_restart(key)]
    return payload


@router.get("/api/settings")
async def api_get_settings(request: Request):
    """Effective settings with metadata (default env value, source, range)."""
    return deps.json_response(_payload())


async def _extract_changes(request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    if "changes" in body and isinstance(body.get("changes"), dict) and len(body) == 1:
        return body["changes"]
    return body


@router.patch("/api/settings")
async def api_update_settings(request: Request):
    """Apply partial setting updates; null resets a key to its env/default."""
    app = request.app
    changes = await _extract_changes(request)
    if not changes:
        return deps.json_response(_payload())
    try:
        changed = await settings.update_settings(app.state.db, changes)
    except settings.SettingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await _apply_after_change(app, changed)
    return deps.json_response(_payload(changed))


@router.get("/api/settings/history")
async def api_settings_history(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
):
    app = request.app
    rows = await settings.get_history(app.state.db, limit)
    return deps.json_response({
        "version": settings.version(),
        "history": rows,
    })


@router.get("/api/export/settings")
async def api_export_settings(request: Request, include_secrets: bool = False):
    overrides = settings.get_overrides()
    exported = {}
    for key, value in overrides.items():
        if settings.is_secret(key) and not include_secrets:
            continue
        exported[key] = value
    return deps.json_response({
        "app": "ollabrain",
        "kind": "settings",
        "version": settings.version(),
        "exported_at": time.time(),
        "settings": exported,
    })


@router.post("/api/import/settings")
async def api_import_settings(request: Request):
    app = request.app
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    changes = body.get("settings") if isinstance(body.get("settings"), dict) else body
    if not isinstance(changes, dict):
        raise HTTPException(status_code=400, detail="settings must be a JSON object")
    if not changes:
        return deps.json_response(_payload([]))
    try:
        changed = await settings.update_settings(app.state.db, changes)
    except settings.SettingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    await _apply_after_change(app, changed)
    return deps.json_response(_payload(changed))
