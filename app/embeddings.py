"""Embeddings proxy: /api/embed, /api/embeddings and /v1/embeddings."""

import base64
import json
import struct
import time
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from . import database
from . import router as router_mod
from .model_catalog import classify

router = APIRouter()


async def _model_kind(db, model):
    override = (await database.get_model_overrides(db)).get(model)
    if override:
        return override
    row = await database.execute_fetchone(
        db,
        "SELECT kind, kind_override FROM node_models WHERE model_name=? LIMIT 1",
        (model,),
    )
    if row:
        return row["kind_override"] or row["kind"] or "chat"
    return classify(model)


def _validate_embedding_model(kind, model, style="ollama"):
    if kind != "embedding":
        raise router_mod.make_error(
            400, f"model '{model}' is not supported for embeddings", style,
            "model_not_supported_for_embeddings" if style == "openai" else None)


def _normalize_openai_input(raw):
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw):
        return list(raw)
    raise router_mod.make_error(
        400, "input must be a string or an array of strings", "openai",
        "invalid_request_error")


def _encode_vector(vec, encoding_format):
    if encoding_format == "base64":
        packed = struct.pack("<" + "f" * len(vec), *[float(x) for x in vec])
        return base64.b64encode(packed).decode("ascii")
    return vec


def _openai_embeddings_response(obj, model, encoding_format="float"):
    embs = obj.get("embeddings")
    if embs is None and isinstance(obj.get("embedding"), list):
        embs = [obj["embedding"]]
    if not isinstance(embs, list):
        embs = []
    data = []
    for i, vec in enumerate(embs):
        if not isinstance(vec, list):
            continue
        data.append({
            "object": "embedding",
            "embedding": _encode_vector(vec, encoding_format),
            "index": i,
        })
    tokens = obj.get("prompt_eval_count")
    if not isinstance(tokens, (int, float)):
        tokens = 0
    tokens = int(tokens)
    return {
        "object": "list",
        "data": data,
        "model": obj.get("model") or model,
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }


def _headers(request_id, node, retries, latency_ms, capped):
    return router_mod.response_headers(
        request_id, node.get("name"), retries, latency_ms, capped)


async def _open_embedding_upstream(state, *, model, path, payload,
                                   request_id, style, endpoint):
    try:
        return await router_mod.open_upstream(
            state,
            model=model,
            path=path,
            payload=payload,
            explicit_vals={},
            request_id=request_id,
            style=style,
            endpoint=endpoint,
            prefetch_first=False,
            filter_response=False,
        )
    except Exception:
        state.router.end_request(request_id)
        raise


async def _read_chosen_json(chosen, style):
    prefetched = chosen.get("prefetched_body")
    raw = prefetched if prefetched is not None else await chosen["resp"].aread()
    text = raw.decode("utf-8", "replace").strip()
    try:
        obj = json.loads(text)
    except Exception:
        obj = None
    if not isinstance(obj, dict):
        raise router_mod.make_error(
            502, text or "invalid response from upstream", style,
            "upstream_error" if style == "openai" else None)
    if obj.get("error"):
        raise router_mod.make_error(
            502, str(obj["error"]), style,
            "upstream_error" if style == "openai" else None)
    return obj


async def _log_embedding_request(db, *, request_id, endpoint, model, node_id,
                                 status_code, ok, attempts, retries, latency_ms,
                                 ttft_ms, obj, error, attempts_log):
    try:
        await router_mod.log_request_and_attempts(
            db,
            request_id=request_id,
            endpoint=endpoint,
            model=model,
            node_id=node_id,
            status_code=status_code,
            ok=ok,
            attempts=attempts,
            retries=retries,
            latency_ms=latency_ms,
            ttft_ms=ttft_ms,
            prompt_tokens=(obj.get("prompt_eval_count")
                           if isinstance(obj, dict) else None),
            completion_tokens=None,
            error=error,
            stream=False,
            attempts_log=attempts_log,
        )
    except Exception:
        pass


async def _proxy_native(request, endpoint):
    state = request.app.state
    db = state.db
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail={"error": "invalid JSON body"})
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail={"error": "model required"})

    kind = await _model_kind(db, model)
    _validate_embedding_model(kind, model, "ollama")

    request_id = uuid.uuid4().hex
    chosen = await _open_embedding_upstream(
        state, model=model, path=endpoint, payload=body,
        request_id=request_id, style="ollama", endpoint=endpoint)

    node = chosen["node"]
    node_id = chosen["node_id"]
    resp = chosen["resp"]
    release = chosen["release"]
    attempts = chosen["attempts"]
    retries = max(0, attempts - 1)
    attempts_log = chosen["attempts_log"]
    capped = chosen["capped"]
    start = chosen["started"]
    ttfb_ms = chosen["ttfb_ms"]

    try:
        obj = await _read_chosen_json(chosen, "ollama")
        latency_ms = int((time.time() - start) * 1000)
        await _log_embedding_request(
            db, request_id=request_id, endpoint=endpoint, model=model,
            node_id=node_id, status_code=resp.status_code, ok=True,
            attempts=attempts, retries=retries, latency_ms=latency_ms,
            ttft_ms=ttfb_ms, obj=obj, error=None, attempts_log=attempts_log)
        return JSONResponse(
            content=obj,
            status_code=resp.status_code,
            headers=_headers(request_id, node, retries, latency_ms, capped),
            background=BackgroundTask(release),
        )
    except HTTPException as exc:
        latency_ms = int((time.time() - start) * 1000)
        await _log_embedding_request(
            db, request_id=request_id, endpoint=endpoint, model=model,
            node_id=node_id, status_code=exc.status_code, ok=False,
            attempts=attempts, retries=retries, latency_ms=latency_ms,
            ttft_ms=ttfb_ms, obj=None, error=str(exc.detail),
            attempts_log=attempts_log)
        await release()
        raise
    except Exception:
        await release()
        raise


@router.post("/api/embed")
async def api_embed(request: Request):
    return await _proxy_native(request, "/api/embed")


@router.post("/api/embeddings")
async def api_embeddings(request: Request):
    return await _proxy_native(request, "/api/embeddings")


@router.post("/v1/embeddings")
@router.post("/embeddings")
async def openai_embeddings(request: Request):
    state = request.app.state
    db = state.db
    body = await request.json()
    if not isinstance(body, dict):
        raise router_mod.make_error(
            400, "invalid JSON body", "openai", "invalid_request_error")
    model = body.get("model")
    if not model:
        raise router_mod.make_error(
            400, "model required", "openai", "invalid_request_error")

    kind = await _model_kind(db, model)
    _validate_embedding_model(kind, model, "openai")

    inputs = _normalize_openai_input(body.get("input"))
    encoding_format = body.get("encoding_format") or "float"
    if encoding_format not in ("float", "base64"):
        raise router_mod.make_error(
            400, "encoding_format must be 'float' or 'base64'", "openai",
            "invalid_request_error")

    ollama_body = {"model": model, "input": inputs}
    for key in ("truncate", "keep_alive", "options", "dimensions"):
        if body.get(key) is not None:
            ollama_body[key] = body[key]

    request_id = "embd-" + uuid.uuid4().hex
    endpoint = "/v1/embeddings"
    chosen = await _open_embedding_upstream(
        state, model=model, path="/api/embed", payload=ollama_body,
        request_id=request_id, style="openai", endpoint=endpoint)

    node = chosen["node"]
    node_id = chosen["node_id"]
    resp = chosen["resp"]
    release = chosen["release"]
    attempts = chosen["attempts"]
    retries = max(0, attempts - 1)
    attempts_log = chosen["attempts_log"]
    capped = chosen["capped"]
    start = chosen["started"]
    ttfb_ms = chosen["ttfb_ms"]

    try:
        obj = await _read_chosen_json(chosen, "openai")
        out = _openai_embeddings_response(obj, model, encoding_format)
        latency_ms = int((time.time() - start) * 1000)
        await _log_embedding_request(
            db, request_id=request_id, endpoint=endpoint, model=model,
            node_id=node_id, status_code=resp.status_code, ok=True,
            attempts=attempts, retries=retries, latency_ms=latency_ms,
            ttft_ms=ttfb_ms, obj=obj, error=None, attempts_log=attempts_log)
        return JSONResponse(
            content=out,
            status_code=resp.status_code,
            headers=_headers(request_id, node, retries, latency_ms, capped),
            background=BackgroundTask(release),
        )
    except HTTPException as exc:
        latency_ms = int((time.time() - start) * 1000)
        await _log_embedding_request(
            db, request_id=request_id, endpoint=endpoint, model=model,
            node_id=node_id, status_code=exc.status_code, ok=False,
            attempts=attempts, retries=retries, latency_ms=latency_ms,
            ttft_ms=ttfb_ms, obj=None, error=str(exc.detail),
            attempts_log=attempts_log)
        await release()
        raise
    except Exception:
        await release()
        raise
