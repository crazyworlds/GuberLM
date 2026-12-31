"""Pytest fixtures and mock Ollama server for GuberLM tests."""

import os
import tempfile

# Use a writable temp dir for the SQLite DB (host has no /app). Must be set
# before app.main/config is imported so config.DATA_DIR picks it up.
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="guberlm-test-")

import json
import threading
import time
import socket

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.responses import JSONResponse, StreamingResponse, HTMLResponse

PROBE_MODEL = "probe_check_xyz"


class MockOllama:
    """In-process mock Ollama server implementing the subset of APIs used by tests."""

    def __init__(self, models=None, chat_400=None, chat_limit=None, fail_version=False,
                 fail_tags=False, slow_first_chunk=False, think_reply=False,
                 stream_error_first=None, show_capabilities=None, version="0.40.21-mock",
                 version_mode="ok", tags_mode="ok", chat_reply=None,
                 required_api_key=None, embed_400=None):
        self.required_api_key = required_api_key
        self.models = models or []
        self.chat_400 = chat_400 or {}
        self.embed_400 = embed_400 or {}
        self.chat_limit = chat_limit or {}  # model -> {"num_predict": N, "num_ctx": N}
        self.fail_version = fail_version
        self.fail_tags = fail_tags
        self.slow_first_chunk = slow_first_chunk
        self.think_reply = think_reply
        self.chat_reply = chat_reply
        self.stream_error_first = stream_error_first
        self.show_capabilities = show_capabilities or {}
        self.ollama_version = version
        self.version_mode = version_mode
        self.tags_mode = tags_mode
        self.calls = []  # list of (path, body_dict)
        self.lock = threading.Lock()

    # ----- route handlers -----

    def _unauthorized(self, request):
        if not self.required_api_key:
            return None
        auth = request.headers.get("authorization") or ""
        if auth.strip() == f"Bearer {self.required_api_key}":
            return None
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def version(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        if self.fail_version:
            return JSONResponse({"error": "boom"}, status_code=500)
        if self.version_mode == "html":
            return HTMLResponse("<!doctype html><html><body>Nginx login</body></html>",
                                status_code=200)
        if self.version_mode == "missing":
            return JSONResponse({"status": "ok"})
        if self.version_mode == "empty":
            return JSONResponse({"version": "  "})
        if self.version_mode == "nonstring":
            return JSONResponse({"version": 42})
        if self.version_mode == "list":
            return JSONResponse(["not", "an", "object"])
        return JSONResponse({"version": self.ollama_version})

    async def tags(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        if self.fail_tags:
            return JSONResponse({"error": "boom"}, status_code=500)
        if self.tags_mode == "html":
            return HTMLResponse("<!doctype html><html><body>Portale login</body></html>",
                                status_code=200)
        if self.tags_mode == "missing":
            return JSONResponse({"foo": []})
        if self.tags_mode == "notlist":
            return JSONResponse({"models": "not-a-list"})
        return JSONResponse({"models": self.models})

    async def ps(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        return JSONResponse({
            "models": [{"name": m["name"], "size": m.get("size", 0)} for m in self.models]
        })

    async def show(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        body = await request.json()
        with self.lock:
            self.calls.append(("/api/show", body))
        model = body.get("model", "")
        caps = self.show_capabilities.get(model, []) if isinstance(
            self.show_capabilities, dict) else self.show_capabilities
        return JSONResponse({"name": model, "capabilities": caps or []})

    def _chat_400_msg(self, model):
        if callable(self.chat_400):
            return self.chat_400(model)
        return self.chat_400.get(model) if isinstance(self.chat_400, dict) else self.chat_400

    async def chat(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        body = await request.json()
        with self.lock:
            self.calls.append(("/api/chat", body))
        model = body.get("model")
        msg = self._chat_400_msg(model)
        if msg:
            return JSONResponse({"error": msg}, status_code=400)
        # Reproduce Ollama's rejection of OpenAI-style string tool arguments.
        for m in body.get("messages") or []:
            if isinstance(m, dict) and m.get("role") == "assistant":
                for tc in m.get("tool_calls") or []:
                    fn = (tc or {}).get("function") or {}
                    if isinstance(fn.get("arguments"), str):
                        return JSONResponse(
                            {"error": "Value looks like object, but can't find closing '}' symbol"},
                            status_code=400)
        limits = self.chat_limit.get(model) or {}
        opts = body.get("options") or {}
        for key, maxv in limits.items():
            val = opts.get(key)
            if isinstance(val, (int, float)) and val > maxv:
                return JSONResponse(
                    {"error": f"{key} too high, maximum {maxv}"}, status_code=400)
        stream = bool(body.get("stream", True))
        if not stream:
            content = self.chat_reply if self.chat_reply is not None else "mock response"
            return JSONResponse({
                "model": model,
                "message": {"role": "assistant", "content": content},
                "done": True, "done_reason": "stop",
                "eval_count": 5, "prompt_eval_count": 3,
            })
        err_first = None
        if isinstance(self.stream_error_first, dict):
            err_first = self.stream_error_first.get(model)
        elif isinstance(self.stream_error_first, str):
            err_first = self.stream_error_first
        if err_first and stream:
            async def err_gen():
                yield json.dumps({"error": err_first}) + "\n"
            return StreamingResponse(err_gen(), media_type="application/x-ndjson")

        async def gen():
            if self.slow_first_chunk:
                import anyio
                await anyio.sleep(0.2)
            if self.think_reply:
                _to = chr(60) + "think" + chr(62)
                _tc = chr(60) + "/think" + chr(62)
                yield json.dumps({
                    "model": model,
                    "message": {"role": "assistant", "content": _to + "secret"},
                    "done": False,
                }) + "\n"
                yield json.dumps({
                    "model": model,
                    "message": {"role": "assistant", "content": _tc + "hello "},
                    "done": False,
                }) + "\n"
                yield json.dumps({
                    "model": model,
                    "message": {"role": "assistant", "content": " world"},
                    "done": False,
                }) + "\n"
                yield json.dumps({
                    "model": model,
                    "message": {"role": "assistant", "content": ""},
                    "done": True, "done_reason": "stop", "eval_count": 5,
                    "prompt_eval_count": 3,
                }) + "\n"
                return
            if self.chat_reply is not None:
                reply = str(self.chat_reply)
                if reply:
                    chunk_size = max(1, len(reply) // 3)
                    chunks = [reply[i:i + chunk_size] for i in range(0, len(reply), chunk_size)]
                else:
                    chunks = []
                for part in chunks:
                    yield json.dumps({
                        "model": model,
                        "message": {"role": "assistant", "content": part},
                        "done": False,
                    }) + "\n"
                yield json.dumps({
                    "model": model,
                    "message": {"role": "assistant", "content": ""},
                    "done": True, "done_reason": "stop", "eval_count": 5,
                    "prompt_eval_count": 3,
                }) + "\n"
                return
            yield json.dumps({
                "model": model, "message": {"role": "assistant", "content": "hello "},
                "done": False,
            }) + "\n"
            yield json.dumps({
                "model": model, "message": {"role": "assistant", "content": "world"},
                "done": True, "done_reason": "stop", "eval_count": 5,
            }) + "\n"
        return StreamingResponse(gen(), media_type="application/x-ndjson")

    async def generate(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        body = await request.json()
        with self.lock:
            self.calls.append(("/api/generate", body))
        return JSONResponse({
            "model": body.get("model"), "response": "mock gen", "done": True,
        })

    async def embed(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        body = await request.json()
        with self.lock:
            self.calls.append(("/api/embed", body))
        model = body.get("model")
        if callable(self.embed_400):
            msg = self.embed_400(model)
        elif isinstance(self.embed_400, dict):
            msg = self.embed_400.get(model)
        else:
            msg = None
        if msg:
            return JSONResponse({"error": msg}, status_code=400)
        raw = body.get("input")
        inputs = raw if isinstance(raw, list) else [raw]
        embs = [[0.1, 0.2, 0.3] for _ in inputs]
        return JSONResponse({
            "model": model, "embeddings": embs,
            "prompt_eval_count": sum(len(str(x)) for x in inputs) // 4,
        })

    async def embeddings(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        body = await request.json()
        with self.lock:
            self.calls.append(("/api/embeddings", body))
        return JSONResponse({"model": body.get("model"), "embedding": [0.1, 0.2, 0.3]})

    async def pull(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        body = await request.json()
        with self.lock:
            self.calls.append(("/api/pull", body))
        model = body.get("model")
        async def gen():
            yield json.dumps({"status": "success", "model": model}) + "\n"
        return StreamingResponse(gen(), media_type="application/x-ndjson")

    async def delete(self, request):
        denied = self._unauthorized(request)
        if denied is not None:
            return denied
        body = await request.json()
        with self.lock:
            self.calls.append(("/api/delete", body))
        return JSONResponse({})


def find_free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_live_mock(models=None, chat_400=None, chat_limit=None, fail_version=False,
                    fail_tags=False, slow_first_chunk=False, think_reply=False,
                    stream_error_first=None, show_capabilities=None, version="0.40.21-mock",
                    version_mode="ok", tags_mode="ok", required_api_key=None,
                    embed_400=None):
    """Start a mock Ollama uvicorn server on an ephemeral port in a daemon thread.

    Returns (base_url, mock_instance, server).
    """
    m = MockOllama(models=models, chat_400=chat_400, chat_limit=chat_limit,
                   fail_version=fail_version, fail_tags=fail_tags,
                   slow_first_chunk=slow_first_chunk, think_reply=think_reply,
                   stream_error_first=stream_error_first,
                   show_capabilities=show_capabilities, version=version,
                   version_mode=version_mode, tags_mode=tags_mode,
                   required_api_key=required_api_key, embed_400=embed_400)
    app = Starlette(routes=[
        Route("/api/version", m.version, methods=["GET"]),
        Route("/api/tags", m.tags, methods=["GET"]),
        Route("/api/ps", m.ps, methods=["GET"]),
        Route("/api/show", m.show, methods=["POST"]),
        Route("/api/chat", m.chat, methods=["POST"]),
        Route("/api/generate", m.generate, methods=["POST"]),
        Route("/api/embed", m.embed, methods=["POST"]),
        Route("/api/embeddings", m.embeddings, methods=["POST"]),
        Route("/api/pull", m.pull, methods=["POST"]),
        Route("/api/delete", m.delete, methods=["DELETE"]),
    ])
    port = find_free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    # wait until ready
    for _ in range(100):
        try:
            httpx.get(url + "/api/version", timeout=1.0)
            break
        except Exception:
            time.sleep(0.05)
    return url, m, server


def tag_model(name, kind="chat", size=1000):
    return {"name": name, "size": size, "details": {}, "kind": kind}


def chat_models():
    return [tag_model(PROBE_MODEL), tag_model("llama3:chat")]


def embedding_models():
    return [tag_model("nomic-embed-text", kind="embedding"),
            tag_model("cloud-model:cloud", kind="cloud")]


async def register_node(app, base_url, name="mock-node", priority=100):
    """Register a mock node against the running FastAPI app state."""
    from app import ollama_client, database
    st = app.state
    db = st.db
    client = ollama_client.make_client({"url": base_url, "insecure_skip_verify": 1})
    await ollama_client.version(client)
    tags = await ollama_client.tags(client)
    node = {
        "name": name, "url": base_url, "priority": priority, "enabled": 1,
        "insecure_skip_verify": 1, "check_interval": 10, "check_timeout": 5,
    }
    node_id = await database.create_node(db, node)
    node["id"] = node_id
    node["online"] = True
    node["last_status"] = "online"
    models = []
    for mk in tags.get("models", []):
        details = mk.get("details") or {}
        models.append({
            "name": mk.get("name"),
            "kind": mk.get("kind", "chat"),
            "size": mk.get("size"),
            "digest": mk.get("digest"),
            "modified_at": mk.get("modified_at"),
            "details_json": json.dumps(details),
        })
    st.catalog[node_id] = models
    st.nodes.append(node)
    st.clients[node_id] = client
    await database.upsert_node_models(db, node_id, models)
    return node_id
