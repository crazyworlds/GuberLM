"""OpenAI-compatible API bridge: /v1/chat/completions and /chat/completions."""

import copy
import json
import time
import uuid

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse, JSONResponse
from starlette.background import BackgroundTask

from . import database, token_estimation, settings
from . import response_filter as filter_mod
from . import router as router_mod
from .model_catalog import classify


def new_id():
    return "chatcmpl-" + uuid.uuid4().hex


def _normalize_messages_for_ollama(messages):
    """Adapt OpenAI chat history to the shape Ollama /api/chat expects.

    OpenAI sends assistant tool_calls[].function.arguments as a JSON string,
    while Ollama expects an object (and rejects strings with
    "Value looks like object, but can't find closing '}' symbol").
    Also maps OpenAI tool_call_id results back to Ollama tool_name.
    """
    out = []
    id_to_name = {}
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        msg = copy.deepcopy(m)
        if msg.get("role") == "developer":
            msg["role"] = "system"
        tcs = msg.get("tool_calls")
        if isinstance(tcs, list):
            norm_tcs = []
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        parsed = json.loads(args) if args.strip() else {}
                    except Exception:
                        parsed = {}
                    if not isinstance(parsed, dict):
                        parsed = {"value": parsed}
                    args = parsed
                elif args is None:
                    args = {}
                elif not isinstance(args, dict):
                    args = {"value": args}
                tc_id = tc.get("id")
                name = fn.get("name")
                if tc_id and name:
                    id_to_name[tc_id] = name
                norm = {"function": {"name": name, "arguments": args}}
                if tc_id:
                    norm["id"] = tc_id
                norm_tcs.append(norm)
            msg["tool_calls"] = norm_tcs
        if msg.get("role") == "assistant" and msg.get("content") is None:
            msg["content"] = ""
        out.append(msg)

    for msg in out:
        if msg.get("role") == "tool" and not msg.get("tool_name"):
            tcid = msg.get("tool_call_id")
            if tcid and tcid in id_to_name:
                msg["tool_name"] = id_to_name[tcid]
    return out


def _openai_to_ollama(body: dict) -> dict:
    model = body.get("model")
    messages = _normalize_messages_for_ollama(body.get("messages", []))
    stream = bool(body.get("stream", False))
    options = {}
    mp = body.get("max_tokens")
    if mp is None:
        mp = body.get("max_completion_tokens")
    if mp is None:
        mp = body.get("num_predict")
    if mp is not None:
        options["num_predict"] = int(mp)
    nc = body.get("num_ctx")
    if nc is not None:
        options["num_ctx"] = int(nc)
    for k in ("temperature", "top_p", "top_k", "min_p", "repeat_penalty", "seed", "stop",
              "presence_penalty", "frequency_penalty"):
        if body.get(k) is not None:
            options[k] = body[k]
    tc = body.get("tool_choice")
    if tc is not None:
        options["tool_choice"] = tc
    if body.get("n", 1) > 1:
        raise HTTPException(status_code=400, detail={"error": {
            "message": "n > 1 not supported", "type": "invalid_request_error",
            "code": "unsupported_value"}})
    ollama_body = {"model": model, "messages": messages, "stream": stream, "options": options}
    if body.get("tools"):
        ollama_body["tools"] = body["tools"]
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


async def openai_chat(request: Request):
    state = request.app.state
    db = state.db
    body = await request.json()
    model = body.get("model")
    if not model:
        raise HTTPException(status_code=400, detail={"error": {
            "message": "model required", "type": "invalid_request_error", "code": "model_not_found"}})
    stream = bool(body.get("stream", False))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

    kind = await _model_kind(db, model)
    if kind in ("embedding", "cloud"):
        raise HTTPException(status_code=400, detail={"error": {
            "message": f"model '{model}' is not supported for chat",
            "type": "invalid_request_error", "code": "model_not_supported_for_chat"}})

    ollama_body = _openai_to_ollama(body)
    options = ollama_body.setdefault("options", {})
    explicit_vals = {}
    if "num_predict" in options:
        explicit_vals["num_predict"] = options["num_predict"]
    if "num_ctx" in options:
        explicit_vals["num_ctx"] = options["num_ctx"]
    if "num_predict" not in options:
        options["num_predict"] = token_estimation.DEFAULT_NUM_PREDICT
    if "num_ctx" not in options:
        est = token_estimation.estimate_tokens(body.get("messages", []), body.get("tools"))
        options["num_ctx"] = token_estimation.scale_num_ctx(est)

    request_id = new_id()
    created = int(time.time())

    try:
        chosen = await router_mod.open_upstream(
            state,
            model=model,
            path="/api/chat",
            payload=ollama_body,
            explicit_vals=explicit_vals,
            request_id=request_id,
            style="openai",
            endpoint="/v1/chat/completions",
            prefetch_first=stream,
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

    if not stream:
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
            latency_ms = int((time.time() - start) * 1000)
            if isinstance(obj, dict) and obj.get("error"):
                await router_mod.log_request_and_attempts(
                    db, request_id=request_id, endpoint="/v1/chat/completions", model=model,
                    node_id=node_id, status_code=502, ok=False, attempts=attempts,
                    retries=retries, latency_ms=latency_ms, ttft_ms=ttfb_ms,
                    error=str(obj.get("error")), stream=False, attempts_log=attempts_log)
                await filter_mod.record_alert_if_needed(
                    db, scanner, request_id=request_id, endpoint="/v1/chat/completions",
                    model=model, node_id=node_id, node_name=node.get("name"), stream=False,
                    state=state, quarantine=bool(settings.get("RESPONSE_FILTER_BLOCK")))
                raise HTTPException(status_code=502, detail={"error": {
                    "message": str(obj.get("error")), "type": "upstream_error",
                    "code": "upstream_error"}})
            out = _ollama_to_openai_nonstream(
                obj, model, request_id, created, strip_think=settings.get("STRIP_THINK_BLOCKS"))
            try:
                async with database.write_transaction(db):
                    if isinstance(obj, dict) and obj.get("eval_count"):
                        await _record_tps(state, db, node_id, model, obj.get("eval_count"),
                                          obj.get("eval_duration"), latency_ms / 1000.0)
                    await router_mod.log_request_and_attempts(
                        db, request_id=request_id, endpoint="/v1/chat/completions", model=model,
                        node_id=node_id, status_code=resp.status_code, ok=True, attempts=attempts,
                        retries=retries, latency_ms=latency_ms, ttft_ms=ttfb_ms,
                        prompt_tokens=out["usage"].get("prompt_tokens"),
                        completion_tokens=out["usage"].get("completion_tokens"),
                        stream=False, attempts_log=attempts_log)
            except Exception:
                pass
            await filter_mod.record_alert_if_needed(
                db, scanner, request_id=request_id, endpoint="/v1/chat/completions",
                model=model, node_id=node_id, node_name=node.get("name"), stream=False,
                state=state, quarantine=bool(settings.get("RESPONSE_FILTER_BLOCK")))
            return JSONResponse(content=out, headers=_headers(latency_ms),
                                background=BackgroundTask(release))
        except HTTPException:
            await release()
            raise
        except Exception:
            await release()
            raise

    async def sse_gen():
        first = True
        prompt_tokens = None
        completion_tokens = None
        eval_duration = None
        error_text = None
        ok = True
        scanner = chosen.get("scanner") or filter_mod.ResponseScanner()
        stripper = token_estimation.ThinkStripper() if settings.get("STRIP_THINK_BLOCKS") else None
        tool_ids = {}
        saw_tools = False
        try:
            async for line in chosen["lines"]:
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue
                try:
                    scanner.feed(filter_mod.extract_text_from_ollama_payload(data))
                except Exception:
                    pass
                if data.get("error"):
                    ok = False
                    error_text = str(data["error"])
                    yield f"data: {json.dumps({'error': {'message': error_text, 'type': 'upstream_error', 'code': 'upstream_error'}})}\n\n"
                    continue
                msg = data.get("message")
                if isinstance(msg, dict):
                    if data.get("prompt_eval_count") is not None:
                        prompt_tokens = data["prompt_eval_count"]
                    if data.get("eval_count") is not None:
                        completion_tokens = data["eval_count"]
                    if data.get("eval_duration") is not None:
                        eval_duration = data["eval_duration"]
                    if stripper is not None:
                        if isinstance(msg.get("content"), str):
                            msg["content"] = stripper.feed(msg["content"])
                            if data.get("done"):
                                tail = stripper.flush()
                                if tail:
                                    msg["content"] += tail
                        msg.pop("thinking", None)
                        data.pop("thinking", None)
                if msg and msg.get("tool_calls"):
                    saw_tools = True
                chunk = _ollama_to_openai_chunk(
                    data, model, request_id, created, first,
                    final=bool(data.get("done")), include_usage=include_usage,
                    tool_ids=tool_ids, saw_tools=saw_tools)
                first = False
                yield f"data: {json.dumps(chunk)}\n\n"
                if bool(data.get("done")):
                    if ok:
                        await _record_tps(
                            state, db, node_id, model, completion_tokens,
                            eval_duration, (time.time() - start))
                    yield "data: [DONE]\n\n"
                    break
        except Exception as exc:
            ok = False
            error_text = str(exc)
            yield f"data: {json.dumps({'error': {'message': error_text, 'type': 'upstream_error', 'code': 'upstream_error'}})}\n\n"
        finally:
            latency_ms = int((time.time() - start) * 1000)
            try:
                async with database.write_transaction(db):
                    if ok:
                        await _record_tps(
                            state, db, node_id, model, completion_tokens,
                            eval_duration, (time.time() - start))
                    await router_mod.log_request_and_attempts(
                        db, request_id=request_id, endpoint="/v1/chat/completions", model=model,
                        node_id=node_id, status_code=200 if ok else 502, ok=ok, attempts=attempts,
                        retries=retries, latency_ms=latency_ms, ttft_ms=ttfb_ms,
                        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                        error=error_text, stream=True, attempts_log=attempts_log)
            except Exception:
                pass
            try:
                await filter_mod.record_alert_if_needed(
                    db, scanner, request_id=request_id,
                    endpoint="/v1/chat/completions", model=model,
                    node_id=node_id, node_name=node.get("name"), stream=True,
                    state=state, quarantine=bool(settings.get("RESPONSE_FILTER_BLOCK")))
            except Exception:
                pass
            await release()

    return StreamingResponse(
        sse_gen(), media_type="text/event-stream",
        headers=_headers(int((time.time() - start) * 1000)),
        background=BackgroundTask(release))


def _ollama_to_openai_chunk(data, model, request_id, created, first, final=False,
                            include_usage=False, tool_ids=None, saw_tools=False):
    msg = data.get("message", {}) or {}
    delta = {"role": msg.get("role", "assistant")}
    content = msg.get("content")
    if content:
        delta["content"] = content
    thinking = msg.get("thinking")
    if thinking and not settings.get("STRIP_THINK_BLOCKS"):
        delta["reasoning_content"] = thinking
    tc = msg.get("tool_calls")
    if tc:
        delta["tool_calls"] = []
        for i, t in enumerate(tc):
            fn = t.get("function", {})
            args = fn.get("arguments", "")
            if not isinstance(args, str):
                args = json.dumps(args)
            idx = t.get("index", i)
            if tool_ids is not None:
                tid = tool_ids.get(idx)
                if tid is None:
                    tid = t.get("id") or ("call_" + uuid.uuid4().hex[:8])
                    tool_ids[idx] = tid
            else:
                tid = t.get("id") or ("call_" + uuid.uuid4().hex[:8])
            delta["tool_calls"].append({
                "index": idx,
                "id": tid,
                "type": "function",
                "function": {"name": fn.get("name"), "arguments": args},
            })
    finish_reason = None
    if data.get("done"):
        if tc or saw_tools:
            finish_reason = "tool_calls"
        elif data.get("done_reason") == "length":
            finish_reason = "length"
        else:
            finish_reason = "stop"
    chunk = {
        "id": request_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if final:
        chunk["choices"][0]["finish_reason"] = finish_reason or "stop"
        if include_usage and data.get("eval_count") is not None:
            chunk["usage"] = {
                "prompt_tokens": data.get("prompt_eval_count", 0),
                "completion_tokens": data.get("eval_count", 0),
                "total_tokens": data.get("prompt_eval_count", 0) + data.get("eval_count", 0),
            }
    return chunk


def _ollama_to_openai_nonstream(obj, model, request_id, created, strip_think=False):
    msg = obj.get("message", {}) or {}
    content = msg.get("content", "")
    if strip_think and isinstance(content, str):
        content = token_estimation.strip_think_text(content)
    omsg = {"role": msg.get("role", "assistant"), "content": content}
    if msg.get("thinking") and not strip_think:
        omsg["reasoning_content"] = msg["thinking"]
    tc = msg.get("tool_calls")
    if tc:
        omsg["tool_calls"] = []
        for t in tc:
            fn = t.get("function", {})
            args = fn.get("arguments", "{}")
            if not isinstance(args, str):
                args = json.dumps(args)
            omsg["tool_calls"].append({
                "id": t.get("id") or ("call_" + uuid.uuid4().hex[:8]),
                "type": "function",
                "function": {"name": fn.get("name"), "arguments": args},
            })
    finish_reason = "tool_calls" if tc else (obj.get("done_reason") or "stop")
    usage = obj.get("usage") or {
        "prompt_tokens": obj.get("prompt_eval_count", 0),
        "completion_tokens": obj.get("eval_count", 0),
    }
    usage["total_tokens"] = usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
    return {
        "id": request_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": omsg, "finish_reason": finish_reason}],
        "usage": usage,
    }
