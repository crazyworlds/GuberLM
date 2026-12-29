"""Anthropic Messages API bridge: /olla/anthropic/v1/messages and /anthropic/v1/messages.

Translates Anthropic Messages format to/from Ollama /api/chat. Streaming supported via SSE.
"""

import json
import time
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse, JSONResponse
from starlette.background import BackgroundTask

from . import database, token_estimation, settings
from . import router as router_mod
from .model_catalog import classify


def new_id():
    return "msg_" + uuid.uuid4().hex


def _anthropic_to_ollama(body: dict) -> dict:
    model = body.get("model")
    messages = []
    system = body.get("system")
    if isinstance(system, str) and system.strip():
        messages.append({"role": "system", "content": system})
    elif isinstance(system, list):
        sys_text = " ".join(
            b.get("text", "") for b in system if isinstance(b, dict) and b.get("type") == "text"
        )
        if sys_text.strip():
            messages.append({"role": "system", "content": sys_text})
    for m in body.get("messages", []) or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        content = m.get("content")
        if isinstance(content, list):
            text_parts = []
            for b in content:
                if isinstance(b, dict) and b.get("type") == "text":
                    text_parts.append(b.get("text", ""))
            content = "\n".join(text_parts)
        messages.append({"role": role, "content": content if isinstance(content, str) else ""})
    stream = bool(body.get("stream", False))
    options = {}
    mt = body.get("max_tokens")
    if mt is not None:
        options["num_predict"] = int(mt)
    for k in ("temperature", "top_p", "top_k", "stop_sequences"):
        v = body.get(k)
        if v is not None:
            if k == "stop_sequences":
                options["stop"] = v
            else:
                options[k] = v
    ollama_body = {"model": model, "messages": messages, "stream": stream, "options": options}
    return ollama_body


async def _model_kind(db, model):
    override = (await database.get_model_overrides(db)).get(model)
    if override:
        return override
    row = await database.execute_fetchone(
        db, "SELECT kind, kind_override FROM node_models WHERE model_name=? LIMIT 1", (model,))
    if row:
        return row["kind_override"] or row["kind"] or "chat"
    return classify(model)


async def anthropic_messages(request: Request):
    state = request.app.state
    db = state.db
    body = await request.json()
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail={"type": "error", "error": {"type": "invalid_request_error", "message": "model required"}})
    stream = bool(body.get("stream", False))

    kind = await _model_kind(db, model)
    if kind in ("embedding", "cloud"):
        raise HTTPException(status_code=400, detail={"type": "error", "error": {"type": "invalid_request_error", "message": f"model '{model}' not supported for chat"}})

    ollama_body = _anthropic_to_ollama(body)
    options = ollama_body.setdefault("options", {})
    explicit_vals = {}
    if "num_predict" in options:
        explicit_vals["num_predict"] = options["num_predict"]
    if "num_ctx" in options:
        explicit_vals["num_ctx"] = options["num_ctx"]
    if "num_predict" not in options:
        options["num_predict"] = token_estimation.DEFAULT_NUM_PREDICT
    if "num_ctx" not in options:
        est = token_estimation.estimate_tokens(body.get("messages", []), None)
        options["num_ctx"] = token_estimation.scale_num_ctx(est)

    request_id = new_id()
    int(time.time())
    try:
        chosen = await router_mod.open_upstream(
            state, model=model, path="/api/chat", payload=ollama_body,
            explicit_vals=explicit_vals, request_id=request_id, style="anthropic",
            endpoint="/v1/messages", prefetch_first=stream,
            session_id=request.headers.get("x-session-id", ""), filter_response=True,
        )
    except Exception:
        state.router.end_request(request_id)
        raise

    chosen["node"]
    node_id = chosen["node_id"]
    resp = chosen["resp"]
    release = chosen["release"]
    attempts = chosen["attempts"]
    retries = max(0, attempts - 1)
    attempts_log = chosen["attempts_log"]
    chosen["capped"]
    start = chosen["started"]
    ttfb_ms = chosen["ttfb_ms"]

    if not stream:
        try:
            prefetched = chosen.get("prefetched_body")
            raw = prefetched if prefetched is not None else await resp.aread()
            text = raw.decode("utf-8", "replace").strip()
            try:
                obj = json.loads(text)
            except Exception:
                obj = {"error": text}
            msg = obj.get("message", {}) or {}
            content_text = msg.get("content", "")
            if settings.get("STRIP_THINK_BLOCKS") and isinstance(content_text, str):
                content_text = token_estimation.strip_think_text(content_text)
            out = {
                "id": request_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": content_text}],
                "stop_reason": "end_turn" if obj.get("done") else "max_tokens",
                "stop_sequence": None,
                "usage": {
                    "input_tokens": obj.get("prompt_eval_count", 0),
                    "output_tokens": obj.get("eval_count", 0),
                },
            }
            latency_ms = int((time.time() - start) * 1000)
            await router_mod.log_request_and_attempts(
                db, request_id=request_id, endpoint="/v1/messages", model=model,
                node_id=node_id, status_code=resp.status_code, ok=True, attempts=attempts,
                retries=retries, latency_ms=latency_ms, ttft_ms=ttfb_ms,
                prompt_tokens=out["usage"]["input_tokens"],
                completion_tokens=out["usage"]["output_tokens"],
                stream=False, attempts_log=attempts_log)
            return JSONResponse(content=out, headers={"x-request-id": request_id},
                               background=BackgroundTask(release))
        except Exception:
            await release()
            raise

    async def sse_gen():
        msg_id = request_id
        yield f"event: message_start\ndata: {json.dumps({'type':'message_start','message':{'id':msg_id,'type':'message','role':'assistant','model':model,'content':[],'stop_reason':None,'stop_sequence':None,'usage':{'input_tokens':0,'output_tokens':0}}})}\n\n"
        yield f"event: content_block_start\ndata: {json.dumps({'type':'content_block_start','index':0,'content_block':{'type':'text','text':''}})}\n\n"
        prompt_tokens = 0
        completion_tokens = 0
        try:
            async for line in chosen["lines"]:
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue
                msg = data.get("message", {}) or {}
                content = msg.get("content")
                if content:
                    yield f"event: content_block_delta\ndata: {json.dumps({'type':'content_block_delta','index':0,'delta':{'type':'text_delta','text':content}})}\n\n"
                if data.get("prompt_eval_count") is not None:
                    prompt_tokens = data["prompt_eval_count"]
                if data.get("eval_count") is not None:
                    completion_tokens = data["eval_count"]
                if data.get("eval_duration") is not None:
                    data["eval_duration"]
                if data.get("done"):
                    yield f"event: content_block_stop\ndata: {json.dumps({'type':'content_block_stop','index':0})}\n\n"
                    yield f"event: message_delta\ndata: {json.dumps({'type':'message_delta','delta':{'stop_reason':'end_turn','stop_sequence':None},'usage':{'output_tokens':completion_tokens}})}\n\n"
                    yield f"event: message_stop\ndata: {json.dumps({'type':'message_stop'})}\n\n"
                    break
        except Exception as exc:
            yield f"event: error\ndata: {json.dumps({'type':'error','error':{'type':'api_error','message':str(exc)}})}\n\n"
        finally:
            latency_ms = int((time.time() - start) * 1000)
            try:
                async with database.write_transaction(db):
                    await router_mod.log_request_and_attempts(
                        db, request_id=request_id, endpoint="/v1/messages", model=model,
                        node_id=node_id, status_code=200, ok=True, attempts=attempts,
                        retries=retries, latency_ms=latency_ms, ttft_ms=ttfb_ms,
                        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                        stream=True, attempts_log=attempts_log)
            except Exception:
                pass
            await release()

    return StreamingResponse(sse_gen(), media_type="text/event-stream",
                            headers={"x-request-id": request_id},
                            background=BackgroundTask(release))
