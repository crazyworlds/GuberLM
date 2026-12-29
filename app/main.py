"""OllamaBrain FastAPI application: wiring, auth middleware and lifespan."""

import asyncio
import hmac
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import config, database, ollama_client, settings
from . import worker as worker_mod
from .chat import router as chat_router
from .embeddings import router as embeddings_router
from . import anthropic_bridge
from .router import Router
from .routers import metrics as metrics_router
from .routers import models as models_router
from .routers import nodes as nodes_router
from .routers import settings as settings_router
from .routers import system as system_router
from .routers import telemetry as telemetry_router

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

app = FastAPI(title="OllamaBrain")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(chat_router)
app.include_router(embeddings_router)
app.add_api_route("/v1/messages", anthropic_bridge.anthropic_messages, methods=["POST"])
app.add_api_route("/anthropic/v1/messages", anthropic_bridge.anthropic_messages, methods=["POST"])
app.include_router(nodes_router.router)
app.include_router(models_router.router)
app.include_router(telemetry_router.router)
app.include_router(system_router.router)
app.include_router(settings_router.router)
app.include_router(metrics_router.router)

# Paths reachable without inbound auth so the dashboard can load and ask for a key.
_AUTH_EXEMPT_PATHS = {"/", "/healthz", "/favicon.ico"}


def _extract_inbound_api_key(request: Request):
    auth = request.headers.get("authorization") or ""
    parts = auth.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    x_key = request.headers.get("x-api-key") or ""
    return x_key.strip()


def _inbound_api_keys():
    """Accepted keys: env bootstrap key (always) plus DB-managed key if set."""
    keys = []
    env_key = (config.OLLABRAIN_API_KEY or "").strip()
    if env_key:
        keys.append(env_key)
    db_key = str(settings.get("OLLABRAIN_API_KEY") or "").strip()
    if db_key and db_key not in keys:
        keys.append(db_key)
    return keys


@app.middleware("http")
async def _inbound_api_key_middleware(request: Request, call_next):
    keys = _inbound_api_keys()
    path = request.url.path
    if (not keys or path in _AUTH_EXEMPT_PATHS
            or path.startswith("/static/")):
        return await call_next(request)
    supplied = _extract_inbound_api_key(request)
    if not supplied or not any(hmac.compare_digest(supplied, key) for key in keys):
        return JSONResponse(
            status_code=401,
            content={"detail": "unauthorized"},
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await call_next(request)


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Render error-shaped details at top level (native Ollama / OpenAI shape)."""
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail:
        content = detail
    else:
        content = {"detail": detail}
    return JSONResponse(status_code=exc.status_code, content=content)


# ---------- lifespan ----------

@asynccontextmanager
async def lifespan(app_: FastAPI):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    settings.clear_cache()
    db = await database.init_db(config.DB_PATH)
    app_.state.db = db
    settings.apply_log_level(configure=True)
    app_.state.read_dbs = []
    app_.state.read_idx = 0
    try:
        app_.state.read_dbs = await database.init_read_pool(config.DB_PATH)
    except Exception:
        # Fallback to the main connection if a reader cannot be opened.
        app_.state.read_dbs = []
    loaded_nodes = await database.get_nodes(db)
    for _n in loaded_nodes:
        _n["online"] = _n.get("last_status") == "online"
    app_.state.nodes = loaded_nodes
    app_.state.node_lock = asyncio.Lock()
    app_.state.clients = {
        n["id"]: ollama_client.make_client(n) for n in loaded_nodes
    }
    app_.state.catalog = {}
    app_.state.ps = {}
    app_.state.ps_info = {}
    app_.state.router = Router()
    await app_.state.router.load_from_db(db)
    app_.state.worker = worker_mod.Worker(app_)
    await app_.state.worker.start()
    try:
        yield
    finally:
        await app_.state.worker.stop()
        for client in list(app_.state.clients.values()):
            try:
                await client.aclose()
            except Exception:
                pass
        app_.state.clients = {}
        retire_tasks = list(getattr(app_.state, "retire_tasks", set()) or [])
        for task in retire_tasks:
            task.cancel()
        if retire_tasks:
            await asyncio.gather(*retire_tasks, return_exceptions=True)
        await database.close_read_pool(getattr(app_.state, "read_dbs", []))
        app_.state.read_dbs = []
        try:
            await db.close()
        except Exception:
            pass


app.router.lifespan_context = lifespan
