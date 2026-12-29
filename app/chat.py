"""Native Ollama API: /api/chat and /api/generate proxies."""

import json
import time
import uuid

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse
from starlette.background import BackgroundTask

from . import database, token_estimation, settings
from . import response_filter as filter_mod
from . import router as router_mod
from .model_catalog import classify

router = APIRouter()


def _inject_defaults(body, endpoint):
    """Inject default num_predict / scaled num_ctx when the client omitted them."""
    options = body.get("options")
    if not isinstance(options, dict):
        options = {}
        body["options"] = options
    if "num_predict" not in options:
        options["num_predict"] = token_estimation.DEFAULT_NUM_PREDICT
    if "num_ctx" not in options:
        messages = body.get("messages") if endpoint == "chat" else None
        prompt = body.get("prompt") if endpoint == "generate" else None
        est = 0
        if messages:
            est = token_estimation.estimate_tokens(messages, body.get("tools"))
        elif isinstance(prompt, str):
            cpt = max(0.1, float(settings.get("TOKEN_CHARS_PER_TOKEN")))
            est = int(len(prompt) / cpt)
        options["num_ctx"] = token_estimation.scale_num_ctx(est)
    return body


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


def _apply_strip_nonstream(obj):
    if not settings.get("STRIP_THINK_BLOCKS") or not isinstance(obj, dict):
        return obj
    msg = obj.get("message")
    if isinstance(msg, dict):
        if isinstance(msg.get("content"), str):
            msg["content"] = token_estimation.strip_think_text(msg["content"])
        msg.pop("thinking", None)
    if isinstance(obj.get("response"), str):
        obj["response"] = token_estimation.strip_think_text(obj["response"])
    obj.pop("thinking", None)
    return obj


async def _record_tps(state, db, node_id, model, completion_tokens,
                      eval_duration_ns, elapsed_s):
    tps = token_estimation.compute_tps(
        None, completion_tokens, eval_duration_ns, elapsed_s)
    if tps:
        try:
            state.router.update_tps(node_id, model, tps)
            await database.save_routing_tps(db, node_id, model, tps)
        except Exception:
            pass


async def handle(endpoint, request: Request):
    state = request.app.state
    db = state.db
    body = await request.json()
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail={"error": "model required"})

    kind = await _model_kind(db, model)
    if kind in ("embedding", "cloud"):
        raise HTTPException(
            status_code=400,
            detail={"error": f"model '{model}' is not supported for chat"},
        )

    raw_opts = body.get("options") if isinstance(body.get("options"), dict) else {}
    explicit_vals = {
        k: raw_opts[k]
        for k in ("num_predict", "num_ctx")
        if isinstance(raw_opts.get(k), (int, float))
    }

    endpoint_path = "/api/chat" if endpoint == "chat" else "/api/generate"
    _inject_defaults(body, "chat" if endpoint == "chat" else "generate")
    stream_flag = bool(body.get("stream", True))

    request_id = uuid.uuid4().hex
    try:
        chosen = await router_mod.open_upstream(
            state,
            model=model,
            path=endpoint_path,
            payload=body,
            explicit_vals=explicit_vals,
            request_id=request_id,
            style="ollama",
            endpoint=endpoint_path,
            prefetch_first=stream_flag,
            session_id=request.headers.get("x-session-id", ""),
            filter_response=True,
        )
    except Exception:
        state.router.end_request(request_id)
        raise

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

    def _headers(latency_ms):
        return router_mod.response_headers(
            request_id, node.get("name"), retries, latency_ms, capped
        )

    if not stream_flag:
        try:
            prefetched_body = chosen.get("prefetched_body")
            if prefetched_body is not None:
                raw = prefetched_body
            else:
                raw = await resp.aread()
            text = raw.decode("utf-8", "replace").strip()
            try:
                obj = json.loads(text)
            except Exception:
                obj = {"error": text}
            scanner = chosen.get("scanner") or filter_mod.ResponseScanner()
            if prefetched_body is None:
                try:
                    scanner.feed(filter_mod.extract_text_from_ollama_payload(obj))
                except Exception:
                    pass
            obj = _apply_strip_nonstream(obj)
            latency_ms = int((time.time() - start) * 1000)
            ok = not (isinstance(obj, dict) and obj.get("error"))
            try:
                async with database.write_transaction(db):
                    if ok and isinstance(obj, dict):
                        await _record_tps(
                            state, db, node_id, model,
                            obj.get("eval_count"), obj.get("eval_duration"),
                            latency_ms / 1000.0)
                    await router_mod.log_request_and_attempts(
                        db,
                        request_id=request_id,
                        endpoint=endpoint_path,
                        model=model,
                        node_id=node_id,
                        status_code=resp.status_code if ok else 502,
                        ok=ok,
                        attempts=attempts,
                        retries=retries,
                        latency_ms=latency_ms,
                        ttft_ms=ttfb_ms,
                        prompt_tokens=obj.get("prompt_eval_count") if isinstance(obj, dict) else None,
                        completion_tokens=obj.get("eval_count") if isinstance(obj, dict) else None,
                        error=(str(obj.get("error")) if isinstance(obj, dict) and obj.get("error") else None),
                        stream=False,
                        attempts_log=attempts_log,
                    )
            except Exception:
                pass
            await filter_mod.record_alert_if_needed(
                db, scanner, request_id=request_id, endpoint=endpoint_path,
                model=model, node_id=node_id, node_name=node.get("name"),
                stream=False, state=state,
                quarantine=bool(settings.get("RESPONSE_FILTER_BLOCK")))
            return JSONResponse(
                content=obj,
                status_code=resp.status_code,
                headers=_headers(latency_ms),
                background=BackgroundTask(release),
            )
        except Exception:
            await release()
            raise

    async def stream_gen():
        prompt_tokens = None
        completion_tokens = None
        eval_duration = None
        error_text = None
        ok = True
        scanner = chosen.get("scanner") or filter_mod.ResponseScanner()
        stripper = token_estimation.ThinkStripper() if settings.get("STRIP_THINK_BLOCKS") else None
        try:
            async for line in chosen["lines"]:
                if not line:
                    continue
                parsed = None
                try:
                    parsed = json.loads(line)
                except Exception:
                    pass
                if isinstance(parsed, dict):
                    try:
                        scanner.feed(filter_mod.extract_text_from_ollama_payload(parsed))
                    except Exception:
                        pass
                if stripper is not None and isinstance(parsed, dict):
                    msg = parsed.get("message")
                    if isinstance(msg, dict):
                        if isinstance(msg.get("content"), str):
                            msg["content"] = stripper.feed(msg["content"])
                            if parsed.get("done"):
                                tail = stripper.flush()
                                if tail:
                                    msg["content"] += tail
                        msg.pop("thinking", None)
                    if isinstance(parsed.get("response"), str):
                        parsed["response"] = stripper.feed(parsed["response"])
                        if parsed.get("done"):
                            tail = stripper.flush()
                            if tail:
                                parsed["response"] += tail
                    parsed.pop("thinking", None)
                    yield json.dumps(parsed) + "\n"
                else:
                    yield line + "\n"
                if isinstance(parsed, dict):
                    if parsed.get("error"):
                        error_text = str(parsed["error"])
                        ok = False
                    if parsed.get("prompt_eval_count") is not None:
                        prompt_tokens = parsed["prompt_eval_count"]
                    if parsed.get("eval_count") is not None:
                        completion_tokens = parsed["eval_count"]
                    if parsed.get("eval_duration") is not None:
                        eval_duration = parsed["eval_duration"]
        except Exception as exc:
            ok = False
            error_text = str(exc)
            yield json.dumps({"error": error_text}) + "\n"
        finally:
            latency_ms = int((time.time() - start) * 1000)
            try:
                async with database.write_transaction(db):
                    if ok:
                        await _record_tps(state, db, node_id, model, completion_tokens,
                                          eval_duration, latency_ms / 1000.0)
                    await router_mod.log_request_and_attempts(
                        db,
                        request_id=request_id,
                        endpoint=endpoint_path,
                        model=model,
                        node_id=node_id,
                        status_code=200 if ok else 502,
                        ok=ok,
                        attempts=attempts,
                        retries=retries,
                        latency_ms=latency_ms,
                        ttft_ms=ttfb_ms,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        error=error_text,
                        stream=True,
                        attempts_log=attempts_log,
                    )
            except Exception:
                pass
            try:
                await filter_mod.record_alert_if_needed(
                    db, scanner, request_id=request_id, endpoint=endpoint_path,
                    model=model, node_id=node_id, node_name=node.get("name"),
                    stream=True, state=state,
                    quarantine=bool(settings.get("RESPONSE_FILTER_BLOCK")))
            except Exception:
                pass
            await release()

    return StreamingResponse(
        stream_gen(),
        media_type="application/x-ndjson",
        headers=_headers(int((time.time() - start) * 1000)),
        background=BackgroundTask(release),
    )


@router.post("/api/chat")
async def chat(request: Request):
    return await handle("chat", request)


@router.post("/api/generate")
async def generate(request: Request):
    return await handle("generate", request)
