"""
Async smoke tests for GuberLM using mock Ollama servers.

Run with: python -m pytest tests/ -v
"""

import asyncio
import json
import time as _time
import pytest
from httpx import ASGITransport, AsyncClient

import app.main
from tests.conftest import (
    start_live_mock,
    chat_models,
    embedding_models,
    PROBE_MODEL,
    register_node,
)

from app.yaml_import import parse_endpoints


MOCK_SERVERS = []


@pytest.fixture(autouse=True)
def _shutdown_mocks():
    yield
    for s in MOCK_SERVERS:
        try:
            s.should_exit = True
        except Exception:
            pass
    MOCK_SERVERS.clear()


def _mk(models=None, chat_400=None, chat_limit=None, slow_first_chunk=False,
        think_reply=False, stream_error_first=None, show_capabilities=None,
        version="0.40.21-mock", version_mode="ok", tags_mode="ok",
        required_api_key=None, embed_400=None):
    url, m, s = start_live_mock(models=models, chat_400=chat_400,
                                chat_limit=chat_limit,
                                slow_first_chunk=slow_first_chunk,
                                think_reply=think_reply,
                                stream_error_first=stream_error_first,
                                show_capabilities=show_capabilities,
                                version=version,
                                version_mode=version_mode,
                                tags_mode=tags_mode,
                                required_api_key=required_api_key,
                                embed_400=embed_400)
    MOCK_SERVERS.append(s)
    return url, m, s


def _sse_events(text):
    events = []
    for block in text.split("\n\n"):
        for line in block.split("\n"):
            if line.startswith("data:"):
                try:
                    events.append(json.loads(line[5:].strip()))
                except Exception:
                    pass
    return events


def run_test(body):
    """Run an async test body against the FastAPI app (lifespan included)."""

    async def _go():
        import os
        import tempfile
        from app import config

        # Isolate every test: fresh writable DATA_DIR + DB file.
        d = tempfile.mkdtemp(prefix="guberlm-test-")
        config.DATA_DIR = d
        config.DB_PATH = os.path.join(d, "guberlm.db")

        async with app.main.lifespan(app.main.app):
            transport = ASGITransport(app=app.main.app)
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                return await body(c)

    return asyncio.run(_go())


def test_healthz():
    async def _go(c):
        r = await c.get("/healthz")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

    run_test(_go)


def test_ui_root():
    async def _go(c):
        r = await c.get("/")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        h = await c.head("/")
        assert h.status_code == 200
        # Fully self-hosted UI assets: no external CDN dependency.
        assert "cdn.tailwindcss.com" not in r.text
        assert "/static/tailwind.min.js" in r.text
        assert "/static/alpine.min.js" in r.text
        assert "/static/app.css" in r.text
        assert "/static/app.js" in r.text
        assert "Importa YAML Olla" in r.text
        assert "/static/logo.svg" in r.text
        assert "<style>" not in r.text
        assert "<script>" not in r.text
        for asset in ("/static/tailwind.min.js", "/static/alpine.min.js"):
            a = await c.get(asset)
            assert a.status_code == 200, asset
            assert len(a.content) > 10000
        css = await c.get("/static/app.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        assert len(css.content) > 5000
        js = await c.get("/static/app.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        assert len(js.content) > 20000
        logo = await c.get("/static/logo.svg")
        assert logo.status_code == 200
        assert "svg" in logo.headers["content-type"]

    run_test(_go)


def test_ui_static_js_syntax_and_app_definition():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node non disponibile per il check sintattico del frontend")
    static = Path(__file__).resolve().parent.parent / "app" / "static"
    js_path = static / "app.js"
    assert js_path.exists()
    check = subprocess.run([node, "--check", str(js_path)],
                           capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
    # Evaluate the script with a minimal window stub and verify the Alpine
    # component factory is defined and returns the expected methods.
    harness = (
        "const fs = require('fs');\n"
        "const src = fs.readFileSync(process.argv[1], 'utf8');\n"
        "const fakeWindow = { fetch: () => Promise.resolve({ status: 200 }) };\n"
        "const obj = new Function('window', src + '\\nreturn app();')(fakeWindow);\n"
        "if (typeof obj !== 'object' || typeof obj.initUI !== 'function' "
        "|| typeof obj.load !== 'function' || typeof obj.switchTab !== 'function') "
        "{ process.exit(1); }\n"
    )
    result = subprocess.run([node, "-e", harness, str(js_path)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    # The HTML must reference the extracted stylesheet and script only.
    html = (static / "index.html").read_text(encoding="utf-8")
    assert 'href="/static/app.css"' in html
    assert 'src="/static/app.js"' in html
    assert "<style>" not in html and "<script>" not in html


def test_chat_defaults_and_streaming():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url, name="mock-node")
        body = {"model": PROBE_MODEL, "stream": True}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("application/x-ndjson")
        text = r.text
        assert "hello" in text and "world" in text
        opts = mock.calls[0][1]["options"]
        assert opts.get("num_predict") == 32768
        assert opts.get("num_ctx") == 32768
        assert r.headers.get("X-GuberLM-Request-Id")

    run_test(_go)


def test_chat_explicit_16384_honored():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        body = {"model": PROBE_MODEL, "stream": False, "options": {"num_predict": 16384}}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        opts = mock.calls[0][1]["options"]
        assert opts.get("num_predict") == 16384

    run_test(_go)


def test_num_ctx_scaling_long_prompt():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        long_content = "x" * 120000  # ~30000 tokens estimate -> 65536
        body = {"model": PROBE_MODEL, "stream": True,
                "messages": [{"role": "user", "content": long_content}]}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        opts = mock.calls[0][1]["options"]
        assert opts.get("num_ctx") == 65536

    run_test(_go)


def test_failover_on_400_then_success():
    async def _go(c):
        url1, m1, _ = _mk(models=chat_models(),
                          chat_400={PROBE_MODEL: "num_predict too high, maximum 8192"})
        url2, m2, _ = _mk(models=chat_models())
        try:
            await register_node(app.main.app, url1, name="fail-node", priority=100)
            await register_node(app.main.app, url2, name="ok-node", priority=100)
            body = {"model": PROBE_MODEL, "stream": True}
            r = await c.post("/api/chat", json=body)
            assert r.status_code == 200, r.text
            assert m1.calls, "fail node should have been tried"
            assert any(p == "/api/chat" for p, _ in m2.calls), \
                "ok node should have served the request"
        finally:
            pass

    run_test(_go)


def test_embed_model_rejected_openai():
    async def _go(c):
        url, mock, _ = _mk(models=embedding_models())
        await register_node(app.main.app, url)
        body = {"model": "nomic-embed-text", "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 400
        j = r.json()
        assert "not supported for chat" in j["error"]["message"]

    run_test(_go)


def test_dashboard_shape():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        r = await c.get("/api/dashboard")
        assert r.status_code == 200
        j = r.json()
        assert "summary" in j and "nodes" in j
        assert j["summary"]["online_nodes"] >= 1

    run_test(_go)


def test_tags_includes_kind():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        r = await c.get("/api/tags")
        assert r.status_code == 200
        names = [m["name"] for m in r.json()["models"]]
        assert PROBE_MODEL in names
        for m in r.json()["models"]:
            assert "kind" in m
            assert isinstance(m.get("digest"), str) and len(m["digest"]) >= 12
            assert isinstance(m.get("modified_at"), str) and m["modified_at"]

    run_test(_go)


def test_ps_endpoint():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        r = await c.get("/api/ps")
        assert r.status_code == 200

    run_test(_go)


def test_show_endpoint():
    async def _go(c):
        url, mock, _ = _mk(
            models=chat_models(),
            show_capabilities={PROBE_MODEL: ["completion", "tools"]},
        )
        await register_node(app.main.app, url)
        r = await c.post("/api/show", json={"model": PROBE_MODEL, "name": ""})
        assert r.status_code == 200
        j = r.json()
        assert j["name"] == PROBE_MODEL
        assert "tools" in j["capabilities"]
        calls = [b for p, b in mock.calls if p == "/api/show"]
        assert calls and calls[-1]["model"] == PROBE_MODEL
        assert calls[-1]["name"] == PROBE_MODEL
        r = await c.post("/api/show", json={"model": "missing:latest"})
        assert r.status_code == 404
        assert "not found" in r.json()["error"]

    run_test(_go)


def test_openai_models():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        for path in ("/v1/models", "/models"):
            r = await c.get(path)
            assert r.status_code == 200, path
            ids = [d["id"] for d in r.json()["data"]]
            assert PROBE_MODEL in ids

    run_test(_go)


def test_openai_chat_nonstream():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        body = {"model": PROBE_MODEL, "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["object"] == "chat.completion"
        assert j["choices"][0]["message"]["role"] == "assistant"
        assert "usage" in j

    run_test(_go)


def test_openai_chat_streaming():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        body = {"model": PROBE_MODEL, "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/event-stream")
        text = r.text
        assert "data:" in text
        assert "[DONE]" in text

    run_test(_go)


def test_node_crud():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        r = await c.post("/api/nodes", json={"url": url, "name": "crud-node", "priority": 50})
        assert r.status_code == 201, r.text
        node = r.json()
        nid = node["id"]
        r = await c.get("/api/nodes")
        assert r.status_code == 200
        assert any(n["id"] == nid for n in r.json()["nodes"])
        r = await c.patch(f"/api/nodes/{nid}", json={"priority": 200})
        assert r.status_code == 200, r.text
        assert r.json()["priority"] == 200
        r = await c.post(f"/api/nodes/{nid}/refresh")
        assert r.status_code == 200, r.text
        r = await c.delete(f"/api/nodes/{nid}")
        assert r.status_code == 200, r.text

    run_test(_go)


def test_yaml_import_parse():
    yaml_text = """
discovery:
  static:
    endpoints:
      - url: http://node-a:11434
        name: node-a
        priority: 100
        insecure_skip_verify: true
        check_interval: 5s
        check_timeout: 2s
      - url: http://node-b:11434
        priority: 20
"""
    eps = parse_endpoints(yaml_text)
    assert len(eps) == 2
    assert eps[0]["priority"] == 100
    assert eps[1]["priority"] == 20
    assert eps[0]["insecure_skip_verify"] == 1
    assert eps[0]["check_interval"] == 5
    assert eps[0]["check_timeout"] == 2


def test_yaml_import_reference_shape():
    # Self-contained equivalent of the reference Olla config shape:
    # 28 static endpoints, priorities 100/20, duration strings and TLS flags.
    lines = ["discovery:", "  static:", "    endpoints:"]
    for i in range(28):
        lines += [
            f"      - url: https://node-{i}.example.test:11434",
            f"        name: ollama-remoto-{i}",
            f"        priority: {'20' if i % 3 == 0 else '100'}",
            "        insecure_skip_verify: true",
            "        check_interval: 5s",
            "        check_timeout: 2s",
        ]
    text = "\n".join(lines) + "\n"
    eps = parse_endpoints(text)
    assert len(eps) == 28
    assert all(e["url"].startswith(("http://", "https://")) for e in eps)
    assert any(e["priority"] == 20 for e in eps)
    assert any(e["priority"] == 100 for e in eps)
    assert all(e["check_interval"] == 5 for e in eps)
    assert all(e["check_timeout"] == 2 for e in eps)
    assert all(e["insecure_skip_verify"] == 1 for e in eps)


def test_yaml_import_endpoint():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        yaml_text = f"""
discovery:
  static:
    endpoints:
      - url: {url}
        name: imported-node
        priority: 200
"""
        r = await c.post("/api/import/yaml", content=yaml_text)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["counts"]["added"] == 1
        assert j["counts"]["updated"] == 0

    run_test(_go)


def test_duplicate_url_no_duplicate():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url, name="first")
        r = await c.post("/api/nodes", json={"url": url, "name": "second"})
        assert r.status_code == 400
        assert "duplicate" in r.json()["detail"].lower()

    run_test(_go)


def test_native_embed_rejected():
    async def _go(c):
        url, mock, _ = _mk(models=embedding_models())
        await register_node(app.main.app, url)
        body = {"model": "nomic-embed-text", "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 400
        assert "not supported for chat" in r.json()["error"]

    run_test(_go)


def test_native_embed_proxy():
    async def _go(c):
        url, mock, _ = _mk(models=embedding_models())
        await register_node(app.main.app, url, name="embed-node")
        r = await c.post("/api/embed", json={
            "model": "nomic-embed-text", "input": ["hello", "world"]})
        assert r.status_code == 200, r.text
        j = r.json()
        assert len(j["embeddings"]) == 2
        assert j["embeddings"][0] == [0.1, 0.2, 0.3]
        assert r.headers.get("X-GuberLM-Node") == "embed-node"
        assert r.headers.get("X-GuberLM-Request-Id")
        assert mock.calls[0][0] == "/api/embed"
        assert mock.calls[0][1]["model"] == "nomic-embed-text"
        assert mock.calls[0][1]["input"] == ["hello", "world"]
        reqs = (await c.get("/api/requests?limit=5")).json()["requests"]
        assert reqs[0]["endpoint"] == "/api/embed"
        assert reqs[0]["ok"] == 1

    run_test(_go)


def test_native_embeddings_legacy_proxy():
    async def _go(c):
        url, mock, _ = _mk(models=embedding_models())
        await register_node(app.main.app, url)
        r = await c.post("/api/embeddings", json={
            "model": "nomic-embed-text", "prompt": "hello"})
        assert r.status_code == 200, r.text
        assert r.json()["embedding"] == [0.1, 0.2, 0.3]
        assert mock.calls[0][0] == "/api/embeddings"
        reqs = (await c.get("/api/requests?limit=5")).json()["requests"]
        assert reqs[0]["endpoint"] == "/api/embeddings"

    run_test(_go)


def test_openai_embeddings_proxy():
    async def _go(c):
        url, mock, _ = _mk(models=embedding_models())
        await register_node(app.main.app, url)
        r = await c.post("/v1/embeddings", json={
            "model": "nomic-embed-text", "input": ["a", "bb"]})
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["object"] == "list"
        assert j["model"] == "nomic-embed-text"
        assert [d["index"] for d in j["data"]] == [0, 1]
        assert j["data"][0]["object"] == "embedding"
        assert j["data"][0]["embedding"] == [0.1, 0.2, 0.3]
        assert j["usage"]["prompt_tokens"] >= 0
        assert j["usage"]["total_tokens"] == j["usage"]["prompt_tokens"]
        assert mock.calls[0][0] == "/api/embed"
        assert mock.calls[0][1]["input"] == ["a", "bb"]

        # Single string input is wrapped into a list and returns one item.
        r2 = await c.post("/v1/embeddings", json={
            "model": "nomic-embed-text", "input": "hello"})
        assert r2.status_code == 200, r2.text
        assert len(r2.json()["data"]) == 1
        assert mock.calls[1][1]["input"] == ["hello"]

        # base64 encoding_format returns a string payload.
        r3 = await c.post("/v1/embeddings", json={
            "model": "nomic-embed-text", "input": "hello",
            "encoding_format": "base64"})
        assert r3.status_code == 200, r3.text
        assert isinstance(r3.json()["data"][0]["embedding"], str)
        reqs = (await c.get("/api/requests?limit=5")).json()["requests"]
        assert reqs[0]["endpoint"] == "/v1/embeddings"

    run_test(_go)


def test_embedding_routes_reject_chat_model():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        for path in ("/api/embed", "/api/embeddings"):
            r = await c.post(path, json={
                "model": PROBE_MODEL, "input": "hi", "prompt": "hi"})
            assert r.status_code == 400, r.text
            assert "not supported for embeddings" in r.json()["error"]
        r = await c.post("/v1/embeddings", json={
            "model": PROBE_MODEL, "input": "hi"})
        assert r.status_code == 400, r.text
        assert "not supported for embeddings" in r.json()["error"]["message"]
        assert not mock.calls

    run_test(_go)


def test_embedding_failover_on_upstream_400():
    async def _go(c):
        url_a, mA, _ = _mk(models=embedding_models(),
                           embed_400={"nomic-embed-text": "CUDA out of memory"})
        url_b, mB, _ = _mk(models=embedding_models())
        await register_node(app.main.app, url_a, name="node-a", priority=100)
        await register_node(app.main.app, url_b, name="node-b", priority=100)
        r = await c.post("/api/embed", json={
            "model": "nomic-embed-text", "input": "hello"})
        assert r.status_code == 200, r.text
        assert r.headers.get("X-GuberLM-Node") == "node-b"
        assert r.headers.get("X-GuberLM-Retries") == "1"
        assert len(mA.calls) == 1 and len(mB.calls) == 1

    run_test(_go)


def test_limit_learning_same_node_retry():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models(),
                           chat_limit={PROBE_MODEL: {"num_predict": 8192}})
        await register_node(app.main.app, url)
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200, r.text
        assert "hello" in r.text and "world" in r.text
        # First call uncapped (400), retry on same node capped to learned max.
        assert len(mock.calls) == 2
        assert mock.calls[0][1]["options"]["num_predict"] == 32768
        assert mock.calls[1][1]["options"]["num_predict"] == 8192
        assert "num_predict" in r.headers.get("X-GuberLM-Capped", "")

        # Subsequent request is capped up front (single upstream call).
        r2 = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r2.status_code == 200, r2.text
        assert len(mock.calls) == 3
        assert mock.calls[2][1]["options"]["num_predict"] == 8192
        assert "num_predict" in r2.headers.get("X-GuberLM-Capped", "")

    run_test(_go)


def test_limit_failover_prefers_other_node():
    async def _go(c):
        url_a, mA, _ = _mk(models=chat_models(),
                           chat_limit={PROBE_MODEL: {"num_predict": 8192}})
        url_b, mB, _ = _mk(models=chat_models())
        await register_node(app.main.app, url_a, name="node-a", priority=100)
        await register_node(app.main.app, url_b, name="node-b", priority=100)
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200, r.text
        assert len(mA.calls) == 1, "limited node tried once (no same-node capped retry yet)"
        assert mA.calls[0][1]["options"]["num_predict"] == 32768
        assert len(mB.calls) == 1
        assert mB.calls[0][1]["options"]["num_predict"] == 32768
        assert r.headers.get("X-GuberLM-Node") == "node-b"

    run_test(_go)


def test_learned_limit_persisted_to_db():
    async def _go(c):
        from app import database
        from app.router import Router

        url, mock, _ = _mk(models=chat_models(),
                           chat_limit={PROBE_MODEL: {"num_predict": 8192}})
        nid = await register_node(app.main.app, url)
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200, r.text
        rows = await database.get_routing_stats(app.main.app.state.db)
        row = [x for x in rows if x["node_id"] == nid][0]
        assert row["max_num_predict"] == 8192
        # Fresh router restores the learned limit from SQLite.
        fresh = Router()
        await fresh.load_from_db(app.main.app.state.db)
        assert fresh.get_limit(nid, PROBE_MODEL)["max_num_predict"] == 8192

    run_test(_go)


def test_priority_higher_wins():
    async def _go(c):
        url_low, mLow, _ = _mk(models=chat_models())
        url_high, mHigh, _ = _mk(models=chat_models())
        await register_node(app.main.app, url_low, name="low", priority=20)
        await register_node(app.main.app, url_high, name="high", priority=100)
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": False})
        assert r.status_code == 200, r.text
        assert r.headers.get("X-GuberLM-Node") == "high"
        assert len(mHigh.calls) == 1 and len(mLow.calls) == 0

    run_test(_go)


def test_parallel_inflight_distributes_load():
    async def _go(c):
        url_a, mA, _ = _mk(models=chat_models(), slow_first_chunk=True)
        url_b, mB, _ = _mk(models=chat_models(), slow_first_chunk=True)
        nid_a = await register_node(app.main.app, url_a, name="node-a", priority=100)
        await register_node(app.main.app, url_b, name="node-b", priority=100)
        # node-a is loaded in VRAM, so the first request prefers it.
        app.main.app.state.ps[nid_a] = [PROBE_MODEL]
        body = {"model": PROBE_MODEL, "stream": True}
        r1, r2 = await asyncio.gather(c.post("/api/chat", json=body),
                                      c.post("/api/chat", json=body))
        assert r1.status_code == 200 and r2.status_code == 200
        assert len(mA.calls) == 1, f"node-a calls={len(mA.calls)}"
        assert len(mB.calls) == 1, f"node-b calls={len(mB.calls)}"
        nodes_used = {r1.headers.get("X-GuberLM-Node"),
                      r2.headers.get("X-GuberLM-Node")}
        assert nodes_used == {"node-a", "node-b"}
        # In-flight counters return to zero after streams complete.
        dash = await c.get("/api/dashboard")
        inflight = dash.json()["summary"]["in_flight"]
        assert all(v == 0 for v in inflight.values())

    run_test(_go)


def test_request_logging_dashboard():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200
        reqs = await c.get("/api/requests?limit=10")
        assert reqs.status_code == 200
        rows = reqs.json()["requests"]
        assert rows, "request should be logged"
        top = rows[0]
        assert top["endpoint"] == "/api/chat"
        assert top["model"] == PROBE_MODEL
        assert top["ok"] == 1
        assert top["attempts"] >= 1
        assert isinstance(top["attempts_detail"], list)
        assert len(top["attempts_detail"]) >= 1
        dash = await c.get("/api/dashboard")
        dj = dash.json()
        assert dj["recent_requests"]
        perf = [p for p in dj["performance"] if p["model"] == PROBE_MODEL]
        assert perf and perf[0]["successes"] >= 1
        assert perf[0]["tokens_per_sec"] is not None

    run_test(_go)


def test_yaml_import_json_wrapper():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        yaml_text = f"""
discovery:
  static:
    endpoints:
      - url: {url}
        name: json-imported
        priority: 75
"""
        r = await c.post("/api/import/yaml", json={"yaml": yaml_text})
        assert r.status_code == 200, r.text
        assert r.json()["counts"]["added"] == 1

    run_test(_go)


def test_openai_explicit_max_tokens():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        body = {"model": PROBE_MODEL, "stream": False, "max_tokens": 16384,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 200, r.text
        opts = mock.calls[0][1]["options"]
        assert opts.get("num_predict") == 16384
        assert opts.get("num_ctx") == 32768

    run_test(_go)


def test_native_generate_defaults():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        r = await c.post("/api/generate",
                         json={"model": PROBE_MODEL, "prompt": "hi", "stream": False})
        assert r.status_code == 200, r.text
        opts = mock.calls[0][1]["options"]
        assert opts.get("num_predict") == 32768
        assert opts.get("num_ctx") == 32768

    run_test(_go)


def test_api_version():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url, name="ver-node")
        r = await c.get("/api/version")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["version"] == "0.40.21-mock"
        assert j["node"] == "ver-node"

    run_test(_go)


def test_model_kind_override_allows_chat():
    async def _go(c):
        url, mock, _ = _mk(models=embedding_models())
        await register_node(app.main.app, url)
        body = {"model": "nomic-embed-text", "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 400
        r = await c.post("/api/models/override",
                         json={"model": "nomic-embed-text", "kind": "chat"})
        assert r.status_code == 200, r.text
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 200, r.text
        # tags reflect the override
        tags = await c.get("/api/tags")
        entry = [m for m in tags.json()["models"] if m["name"] == "nomic-embed-text"][0]
        assert entry["kind"] == "chat"

    run_test(_go)


def test_openai_unknown_model_404():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        body = {"model": "does-not-exist", "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 404, r.text
        j = r.json()
        assert j["error"]["code"] == "model_not_found"

    run_test(_go)


def test_stream_error_first_line_failover():
    async def _go(c):
        url_a, mA, _ = _mk(models=chat_models(),
                           stream_error_first={PROBE_MODEL: "upstream exploded"})
        url_b, mB, _ = _mk(models=chat_models())
        await register_node(app.main.app, url_a, name="node-a", priority=100)
        await register_node(app.main.app, url_b, name="node-b", priority=100)
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200, r.text
        assert "hello" in r.text and "world" in r.text
        assert "upstream exploded" not in r.text
        assert r.headers.get("X-GuberLM-Node") == "node-b"
        assert len(mA.calls) == 1 and len(mB.calls) == 1

        # OpenAI streaming also fails over before the first SSE chunk.
        r2 = await c.post("/v1/chat/completions", json={
            "model": PROBE_MODEL, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        assert r2.status_code == 200, r2.text
        assert "[DONE]" in r2.text
        assert "upstream exploded" not in r2.text

    run_test(_go)


def test_think_block_stripping():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models(), think_reply=True)
        await register_node(app.main.app, url)
        body = {"model": PROBE_MODEL, "stream": True}

        # Default: think blocks are preserved.
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        assert "secret" in r.text and "hello" in r.text and "world" in r.text

        r = await c.patch("/api/settings", json={"STRIP_THINK_BLOCKS": True})
        assert r.status_code == 200, r.text
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        assert "secret" not in r.text
        assert "hello" in r.text and "world" in r.text

        r = await c.post("/v1/chat/completions", json={
            "model": PROBE_MODEL, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, r.text
        assert "secret" not in r.text
        assert "hello" in r.text and "world" in r.text

    run_test(_go)


def test_oom_failover_and_cooldown():
    async def _go(c):
        import time as _time
        url_a, mA, _ = _mk(models=chat_models(),
                           chat_400={PROBE_MODEL: "CUDA out of memory"})
        url_b, mB, _ = _mk(models=chat_models())
        await register_node(app.main.app, url_a, name="node-a", priority=100)
        await register_node(app.main.app, url_b, name="node-b", priority=100)
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200, r.text
        assert r.headers.get("X-GuberLM-Node") == "node-b"
        dash = await c.get("/api/dashboard")
        perf = [p for p in dash.json()["performance"]
                if p["node"] == "node-a" and p["model"] == PROBE_MODEL]
        assert perf and perf[0]["cooldown_until"] > _time.time() + 100

    run_test(_go)


def test_show_classification_ambiguous_model():
    async def _go(c):
        models_list = [{"name": "weird_model_xyz", "size": 10, "details": {}}]
        url, mock, _ = _mk(models=models_list,
                           show_capabilities={"weird_model_xyz": ["embedding"]})
        r = await c.post("/api/nodes", json={"url": url, "name": "show-node"})
        assert r.status_code == 201, r.text
        tags = await c.get("/api/tags")
        entry = [m for m in tags.json()["models"] if m["name"] == "weird_model_xyz"][0]
        assert entry["kind"] == "embedding"

    run_test(_go)


def test_openai_tool_history_arguments_normalized():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        body = {
            "model": PROBE_MODEL,
            "stream": False,
            "messages": [
                {"role": "user", "content": "weather?"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {
                        "name": "get_weather",
                        "arguments": "{\"city\": \"Roma\"}"}}
                ]},
                {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
            ],
            "tools": [{"type": "function", "function": {
                "name": "get_weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}],
        }
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 200, r.text
        sent = mock.calls[0][1]
        assistant = [m for m in sent["messages"] if m["role"] == "assistant"][0]
        args = assistant["tool_calls"][0]["function"]["arguments"]
        assert isinstance(args, dict) and args["city"] == "Roma"
        tool_msg = [m for m in sent["messages"] if m["role"] == "tool"][0]
        assert tool_msg.get("tool_name") == "get_weather"

    run_test(_go)


def test_openai_upstream_error_unwrapped():
    async def _go(c):
        nested = json.dumps({"error": "boom upstream"})
        url, mock, _ = _mk(models=chat_models(), chat_400={PROBE_MODEL: nested})
        await register_node(app.main.app, url)
        body = {"model": PROBE_MODEL, "stream": False,
                "messages": [{"role": "user", "content": "hi"}]}
        r = await c.post("/v1/chat/completions", json=body)
        assert r.status_code == 400, r.text
        assert r.json()["error"]["message"] == "boom upstream"

    run_test(_go)


def test_model_lifecycle_pull_delete_unload():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url)
        r = await c.post("/api/models/pull",
                         json={"model": PROBE_MODEL, "all_nodes": True})
        assert r.status_code == 200, r.text
        assert "event: progress" in r.text
        assert "event: end" in r.text
        assert any(p == "/api/pull" for p, _ in mock.calls)

        r = await c.post("/api/models/delete",
                         json={"model": PROBE_MODEL, "all_nodes": True})
        assert r.status_code == 200, r.text
        assert r.json()["results"][0]["ok"] is True

        r = await c.post("/api/models/unload",
                         json={"model": PROBE_MODEL, "all_nodes": True})
        assert r.status_code == 200, r.text
        assert r.json()["results"][0]["ok"] is True

    run_test(_go)


def test_export_yaml_roundtrip():
    async def _go(c):
        import yaml as pyyaml
        url_a, _, _ = _mk(models=chat_models())
        url_b, _, _ = _mk(models=chat_models())
        await register_node(app.main.app, url_a, name="node-a", priority=100)
        await register_node(app.main.app, url_b, name="node-b", priority=20)
        r = await c.get("/api/export/yaml")
        assert r.status_code == 200, r.text
        assert "yaml" in r.headers["content-type"]
        assert "attachment" in r.headers.get("content-disposition", "")
        doc = pyyaml.safe_load(r.text)
        eps = doc["discovery"]["static"]["endpoints"]
        assert [e["name"] for e in eps] == ["node-a", "node-b"]
        assert eps[0]["url"] == url_a and eps[0]["priority"] == 100
        assert eps[0]["name"] == "node-a"
        assert eps[0]["check_interval"] == 10 and eps[0]["check_timeout"] == 5
        assert eps[1]["url"] == url_b and eps[1]["priority"] == 20
        # Export is importable by the YAML importer, also via the API.
        parsed = parse_endpoints(r.text)
        assert len(parsed) == 2
        r_imp = await c.post("/api/import/yaml", content=r.text)
        assert r_imp.status_code == 200, r_imp.text
        assert r_imp.json()["counts"]["updated"] == 2
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert {n["name"]: n["priority"] for n in nodes} == {"node-a": 100, "node-b": 20}

    run_test(_go)


def test_remove_offline_nodes():
    async def _go(c):
        from app import database
        url_a, _, _ = _mk(models=chat_models())
        url_b, _, _ = _mk(models=chat_models())
        nid_a = await register_node(app.main.app, url_a, name="up")
        nid_b = await register_node(app.main.app, url_b, name="down")
        down = [n for n in app.main.app.state.nodes if n["id"] == nid_b][0]
        down["online"] = False
        down["last_status"] = "offline"
        await database.update_node(app.main.app.state.db, nid_b, {"last_status": "offline"})
        r = await c.post("/api/nodes/remove-offline")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["count"] == 1
        assert j["removed"][0]["name"] == "down"
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert [n["name"] for n in nodes] == ["up"]
        assert nid_b not in app.main.app.state.clients
        db_nodes = await database.get_nodes(app.main.app.state.db)
        assert [n["id"] for n in db_nodes] == [nid_a]

    run_test(_go)


def test_smart_pull_skips_old_version_for_new_models():
    async def _go(c):
        r = await c.patch("/api/settings", json={
            "SMART_PULL_MODERN_TAGS": ["qwen4", "gemma4"],
        })
        assert r.status_code == 200, r.text
        old_url, old_mock, _ = _mk(models=chat_models(), version="0.30.9")
        new_url, new_mock, _ = _mk(models=chat_models(), version="0.41.0")
        await register_node(app.main.app, old_url, name="old-node")
        await register_node(app.main.app, new_url, name="new-node")
        r = await c.post("/api/models/pull",
                         json={"model": "qwen4:8b", "all_nodes": True})
        assert r.status_code == 200, r.text
        events = _sse_events(r.text)
        end = [e for e in events if e["event"] == "end"][0]
        summary = end["summary"]
        assert summary["ok"] == 1 and summary["skipped"] == 1
        per = {n["node"]: n for n in summary["per_node"]}
        assert per["old-node"]["status"] == "skipped"
        assert per["new-node"]["status"] == "completed"
        assert "obsoleta" in per["old-node"]["reason"]
        assert "capacità" not in per["old-node"]["reason"]
        assert not any(p == "/api/pull" for p, _ in old_mock.calls)
        assert any(p == "/api/pull" for p, _ in new_mock.calls)
        skip_ev = [e for e in events
                   if e.get("node") == "old-node" and e.get("status") == "skipped"]
        assert skip_ev and "obsoleta" in skip_ev[0]["reason"]

        # force_all bypasses the smart filter and pulls on every node.
        old_mock.calls.clear()
        new_mock.calls.clear()
        r2 = await c.post("/api/models/pull",
                          json={"model": "qwen4:8b", "force_all": True})
        assert r2.status_code == 200
        end2 = [e for e in _sse_events(r2.text) if e["event"] == "end"][0]
        assert end2["summary"]["ok"] == 2 and end2["summary"]["skipped"] == 0
        assert any(p == "/api/pull" for p, _ in old_mock.calls)
        assert any(p == "/api/pull" for p, _ in new_mock.calls)

    run_test(_go)


def test_smart_pull_skips_small_capacity_node():
    async def _go(c):
        from tests.conftest import tag_model
        gib = 1024 ** 3
        small_url, small_mock, _ = _mk(
            models=[tag_model("small:1b", size=2 * gib)], version="0.41.0")
        big_url, big_mock, _ = _mk(
            models=[tag_model("big:30b", size=20 * gib)], version="0.41.0")
        await register_node(app.main.app, small_url, name="small-node")
        await register_node(app.main.app, big_url, name="big-node")
        r = await c.post("/api/models/pull",
                         json={"model": "llama3:70b", "all_nodes": True})
        assert r.status_code == 200, r.text
        end = [e for e in _sse_events(r.text) if e["event"] == "end"][0]
        summary = end["summary"]
        per = {n["node"]: n for n in summary["per_node"]}
        assert per["small-node"]["status"] == "skipped"
        assert "estimated capacity/VRAM insufficient" in per["small-node"]["reason"]
        assert per["big-node"]["status"] == "completed"
        assert not any(p == "/api/pull" for p, _ in small_mock.calls)
        assert any(p == "/api/pull" for p, _ in big_mock.calls)

        r2 = await c.post("/api/models/pull",
                          json={"model": "llama3:70b", "force_all": True})
        assert r2.status_code == 200
        end2 = [e for e in _sse_events(r2.text) if e["event"] == "end"][0]
        assert end2["summary"]["ok"] == 2
        assert any(p == "/api/pull" for p, _ in small_mock.calls)

    run_test(_go)


def test_smart_pull_skips_node_with_oom_history():
    async def _go(c):
        from app import database
        from tests.conftest import tag_model
        gib = 1024 ** 3
        url, mock, _ = _mk(
            models=[tag_model("existing:20b", size=15 * gib)], version="0.41.0")
        nid = await register_node(app.main.app, url, name="oom-node")
        db = app.main.app.state.db
        await database.record_routing_attempt(
            db, nid, "existing:20b", False, error="CUDA out of memory")
        r = await c.post("/api/models/pull",
                         json={"model": "another:30b", "all_nodes": True})
        assert r.status_code == 200, r.text
        end = [e for e in _sse_events(r.text) if e["event"] == "end"][0]
        summary = end["summary"]
        assert summary["skipped"] == 1 and summary["ok"] == 0
        entry = summary["per_node"][0]
        assert entry["status"] == "skipped"
        assert "estimated capacity/VRAM insufficient" in entry["reason"]
        assert "previous OOM" in entry["reason"]
        assert summary["skipped_nodes"][0]["reason"] == entry["reason"]
        assert not any(p == "/api/pull" for p, _ in mock.calls)

    run_test(_go)


def test_smart_pull_uses_observed_vram_peak_against_small_profile_skip():
    async def _go(c):
        from app import database
        from tests.conftest import tag_model
        gib = 1024 ** 3
        url, mock, _ = _mk(
            models=[tag_model("small:1b", size=2 * gib)], version="0.41.0")
        nid = await register_node(app.main.app, url, name="emp-node")
        # Empirical peak shows the node has actually held a large model in VRAM.
        await database.record_node_metrics(
            app.main.app.state.db, nid,
            max_vram_bytes=12 * gib, max_vram_model="big:9b")
        r = await c.post("/api/models/pull",
                         json={"model": "llama3:70b", "all_nodes": True})
        assert r.status_code == 200, r.text
        end = [e for e in _sse_events(r.text) if e["event"] == "end"][0]
        per = {n["node"]: n for n in end["summary"]["per_node"]}
        assert per["emp-node"]["status"] == "completed"
        assert any(p == "/api/pull" for p, _ in mock.calls)

    run_test(_go)


def test_smart_pull_skips_when_observed_vram_peak_is_small():
    async def _go(c):
        from app import database
        gib = 1024 ** 3
        url, mock, _ = _mk(models=[], version="0.41.0")
        nid = await register_node(app.main.app, url, name="tiny-vram-node")
        await database.record_node_metrics(
            app.main.app.state.db, nid,
            max_vram_bytes=4 * gib, max_vram_model="tiny:1b")
        r = await c.post("/api/models/pull",
                         json={"model": "llama3:70b", "all_nodes": True})
        assert r.status_code == 200, r.text
        end = [e for e in _sse_events(r.text) if e["event"] == "end"][0]
        entry = end["summary"]["per_node"][0]
        assert entry["status"] == "skipped"
        assert "estimated capacity/VRAM insufficient" in entry["reason"]
        assert "observed VRAM" in entry["reason"]
        assert "observed VRAM" in entry["capacity"]
        assert "observed VRAM" in end["summary"]["skipped_nodes"][0]["capacity"]
        assert not any(p == "/api/pull" for p, _ in mock.calls)

    run_test(_go)


def test_smart_pull_clears_oom_history_after_success():
    async def _go(c):
        from app import database
        from tests.conftest import tag_model
        gib = 1024 ** 3
        url, mock, _ = _mk(
            models=[tag_model("existing:20b", size=15 * gib)], version="0.41.0")
        nid = await register_node(app.main.app, url, name="recovered-node")
        db = app.main.app.state.db
        await database.record_routing_attempt(
            db, nid, "existing:20b", False, error="CUDA out of memory")
        # A later successful attempt on the same node/model clears the OOM memory,
        # so stale OOM history no longer blocks new pulls on that node.
        await database.record_routing_attempt(db, nid, "existing:20b", True)
        r = await c.post("/api/models/pull",
                         json={"model": "another:30b", "all_nodes": True})
        assert r.status_code == 200, r.text
        end = [e for e in _sse_events(r.text) if e["event"] == "end"][0]
        entry = end["summary"]["per_node"][0]
        assert entry["status"] == "completed"
        assert any(p == "/api/pull" for p, _ in mock.calls)

    run_test(_go)


def test_smart_pull_size_based_oom_check_uses_cluster_catalog():
    async def _go(c):
        from app import database
        from tests.conftest import tag_model
        gib = 1024 ** 3
        oom_url, oom_mock, _ = _mk(
            models=[tag_model("mistery:latest", size=15 * gib)], version="0.41.0")
        other_url, other_mock, _ = _mk(
            models=[tag_model("nostalgic:latest", size=16 * gib)], version="0.41.0")
        nid = await register_node(app.main.app, oom_url, name="oom-node")
        await register_node(app.main.app, other_url, name="other-node")
        db = app.main.app.state.db
        await database.record_routing_attempt(
            db, nid, "mistery:latest", False, error="CUDA out of memory")
        r = await c.post("/api/models/pull",
                         json={"model": "nostalgic:latest", "all_nodes": True})
        assert r.status_code == 200, r.text
        end = [e for e in _sse_events(r.text) if e["event"] == "end"][0]
        per = {n["node"]: n for n in end["summary"]["per_node"]}
        assert per["oom-node"]["status"] == "skipped"
        assert "previous OOM" in per["oom-node"]["reason"]
        assert not any(p == "/api/pull" for p, _ in oom_mock.calls)
        assert any(p == "/api/pull" for p, _ in other_mock.calls)

    run_test(_go)


def test_upstream_timeout_is_logged_and_cooldown_503_explained():
    async def _go(c):
        r = await c.patch("/api/settings", json={"UPSTREAM_READ_TIMEOUT": 0.1})
        assert r.status_code == 200, r.text
        url, mock, _ = _mk(models=chat_models(), slow_first_chunk=True)
        await register_node(app.main.app, url, name="slow-node")
        r = await c.post("/v1/chat/completions", json={
            "model": PROBE_MODEL, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 502, r.text
        msg = r.json()["error"]["message"]
        assert "ReadTimeout" in msg and "timed out" in msg

        # Failed request and its attempt are persisted for the dashboard.
        reqs = await c.get("/api/requests?limit=10")
        top = reqs.json()["requests"][0]
        assert top["status_code"] == 502 and top["ok"] == 0
        assert top["attempts"] == 1
        assert len(top["attempts_detail"]) == 1
        att = top["attempts_detail"][0]
        assert att["status_code"] == 0
        assert "ReadTimeout" in att["error"]
        assert att["node_name"] == "slow-node"

        # Next request during cooldown gets an actionable 503.
        r2 = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r2.status_code == 503, r2.text
        msg2 = r2.json()["error"]
        assert "cooling down" in msg2
        assert "slow-node" in msg2
        assert "ReadTimeout" in msg2

        reqs2 = await c.get("/api/requests?limit=10")
        top2 = reqs2.json()["requests"][0]
        assert top2["status_code"] == 503 and top2["ok"] == 0

    run_test(_go)


def test_connect_error_sets_short_node_cooldown_for_all_models():
    async def _go(c):
        from app import ollama_client, settings
        from tests.conftest import find_free_port
        url_a, mA, _ = _mk(models=chat_models())
        url_b, mB, _ = _mk(models=chat_models())
        nid_a = await register_node(app.main.app, url_a, name="node-a", priority=100)
        await register_node(app.main.app, url_b, name="node-b", priority=100)
        state = app.main.app.state
        router = state.router

        # Point node-a's persistent client at a closed port -> ConnectError.
        old_client = state.clients[nid_a]
        await old_client.aclose()
        closed_url = f"http://127.0.0.1:{find_free_port()}"
        state.clients[nid_a] = ollama_client.make_client(
            {"url": closed_url, "insecure_skip_verify": 1})

        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200, r.text
        assert r.headers.get("X-GuberLM-Node") == "node-b"
        assert r.headers.get("X-GuberLM-Retries") == "1"
        assert router.node_in_cooldown(nid_a)
        assert router.node_cooldowns[nid_a] > _time.time() + 1
        assert router.node_cooldowns[nid_a] <= (
            _time.time() + settings.get("COOLDOWN_NODE_NETWORK_SECONDS") + 1)

        # Another model on the same dead node is skipped without an attempt.
        r2 = await c.post("/api/chat", json={"model": "llama3:chat", "stream": True})
        assert r2.status_code == 200, r2.text
        assert r2.headers.get("X-GuberLM-Node") == "node-b"
        assert r2.headers.get("X-GuberLM-Retries") == "0"
        assert len(mA.calls) == 0 and len(mB.calls) == 2

        # A successful health check clears the node cooldown. The worker
        # reuses the per-node persistent client, so point it back at the live
        # node to simulate recovery.
        await state.clients[nid_a].aclose()
        state.clients[nid_a] = ollama_client.make_client(
            {"url": url_a, "insecure_skip_verify": 1})
        node_a = [n for n in state.nodes if n["id"] == nid_a][0]
        assert await state.worker.check_node(node_a) is True
        assert not router.node_in_cooldown(nid_a)

    run_test(_go)


def test_node_best_performance_records():
    async def _go(c):
        from tests.conftest import tag_model
        gib = 1024 ** 3
        models = [tag_model(PROBE_MODEL, size=2 * gib),
                  tag_model("other:7b", size=5 * gib)]
        url, mock, _ = _mk(models=models)
        r = await c.post("/api/nodes", json={"url": url, "name": "perf-node"})
        assert r.status_code == 201, r.text
        r = await c.post("/api/chat", json={"model": PROBE_MODEL, "stream": True})
        assert r.status_code == 200, r.text
        dash = (await c.get("/api/dashboard")).json()
        nps = [x for x in dash["node_performance"] if x["node"] == "perf-node"]
        assert len(nps) == 1
        np = nps[0]
        assert np["best_tokens_per_sec"] and np["best_tokens_per_sec"] > 0
        assert np["best_tps_model"] == PROBE_MODEL
        assert np["best_ttft_ms"] is not None
        assert np["successes"] >= 1
        assert np["max_model_size_bytes"] >= 5 * gib
        assert np["max_model_size_model"] == "other:7b"
        assert np["max_vram_bytes"] >= 5 * gib
        assert np["max_vram_model"] == "other:7b"
        assert np["max_loaded_vram_bytes"] >= 7 * gib
        assert np["models_ok_count"] == 1
        assert np["top_model"] == PROBE_MODEL
        assert np["top_model_successes"] >= 1
        perf = [p for p in dash["performance"]
                if p["node"] == "perf-node" and p["model"] == PROBE_MODEL][0]
        assert perf["best_tokens_per_sec"] and perf["best_ttft_ms"] is not None

    run_test(_go)


def test_node_metrics_keep_running_max():
    async def _go(c):
        from app import database
        db = app.main.app.state.db
        # Register a node so FK exists.
        url, mock, _ = _mk(models=chat_models())
        nid = await register_node(app.main.app, url, name="peak-node")
        await database.record_node_metrics(
            db, nid, max_vram_bytes=10, max_vram_model="big:1",
            max_loaded_vram_bytes=12, max_loaded_ram_bytes=3,
            max_model_size_bytes=20, max_model_size_model="big:1")
        await database.record_node_metrics(
            db, nid, max_vram_bytes=5, max_vram_model="small:2",
            max_loaded_vram_bytes=4, max_loaded_ram_bytes=1,
            max_model_size_bytes=8, max_model_size_model="small:2")
        row = await database.get_node_metrics(db, nid)
        assert row["max_vram_bytes"] == 10 and row["max_vram_model"] == "big:1"
        assert row["max_loaded_vram_bytes"] == 12
        assert row["max_loaded_ram_bytes"] == 3
        assert row["max_model_size_bytes"] == 20
        assert row["max_model_size_model"] == "big:1"

    run_test(_go)


def test_node_validation_rejects_html_and_bad_json():
    async def _go(c):
        from app import database
        db = app.main.app.state.db
        # /api/version returning HTTP 200 HTML or invalid JSON shapes.
        for mode in ("html", "missing", "empty", "nonstring", "list"):
            url, _, _ = _mk(models=chat_models(), version_mode=mode)
            r = await c.post("/api/nodes", json={"url": url, "name": f"bad-version-{mode}"})
            assert r.status_code == 400, (mode, r.text)
            assert (await c.get("/api/nodes")).json()["nodes"] == []
            assert await database.get_node_models(db) == []
        # /api/tags returning HTTP 200 HTML or missing/not-a-list models.
        for mode in ("html", "missing", "notlist"):
            url, _, _ = _mk(models=chat_models(), tags_mode=mode)
            r = await c.post("/api/nodes", json={"url": url, "name": f"bad-tags-{mode}"})
            assert r.status_code == 400, (mode, r.text)
            assert (await c.get("/api/nodes")).json()["nodes"] == []
            assert await database.get_node_models(db) == []

    run_test(_go)


def test_worker_marks_invalid_node_offline_without_catalog_changes():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        nid = await register_node(app.main.app, url, name="flaky-node")
        state = app.main.app.state
        node = [n for n in state.nodes if n["id"] == nid][0]
        before = list(state.catalog.get(nid) or [])
        worker = state.worker

        # /api/tags now returns an HTML portal with status 200.
        mock.tags_mode = "html"
        ok = await worker.check_node(node)
        assert ok is False
        assert node["online"] is False and node["last_status"] == "offline"
        assert state.catalog.get(nid) == before

        # Discovery loop also marks it offline and keeps the old catalog.
        node["online"] = True
        node["last_status"] = "online"
        await worker.refresh_catalogs()
        assert node["online"] is False and node["last_status"] == "offline"
        assert state.catalog.get(nid) == before

        # Invalid /api/version JSON is also rejected by the health probe.
        mock.tags_mode = "ok"
        mock.version_mode = "missing"
        node["online"] = True
        node["last_status"] = "online"
        ok = await worker.check_node(node)
        assert ok is False
        assert node["online"] is False and node["last_status"] == "offline"

    run_test(_go)


def test_degrade_and_remove_zero_success_nodes():
    async def _go(c):
        from app import database
        db = app.main.app.state.db
        url_a, _, _ = _mk(models=chat_models())
        url_b, _, _ = _mk(models=chat_models())
        url_c, _, _ = _mk(models=chat_models())
        bad = await register_node(app.main.app, url_a, name="bad-node", priority=100)
        few = await register_node(app.main.app, url_b, name="few-fail", priority=100)
        mixed = await register_node(app.main.app, url_c, name="mixed", priority=100)

        # bad-node: 3 failures across 2 models, 0 successes -> qualifies.
        await database.record_routing_attempt(db, bad, "m1", False, error="e1")
        await database.record_routing_attempt(db, bad, "m1", False, error="e2")
        await database.record_routing_attempt(db, bad, "m2", False, error="e3")
        # few-fail: only 2 failures -> does not qualify.
        await database.record_routing_attempt(db, few, "m1", False, error="e")
        await database.record_routing_attempt(db, few, "m1", False, error="e")
        # mixed: has at least 1 success -> does not qualify.
        await database.record_routing_attempt(db, mixed, "m1", True, ttft_ms=10)
        for _ in range(3):
            await database.record_routing_attempt(db, mixed, "m1", False, error="e")

        r = await c.post("/api/nodes/degrade-zero")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["count"] == 1
        assert j["degraded"][0]["name"] == "bad-node"
        assert j["degraded"][0]["failures"] == 3
        assert j["degraded"][0]["successes"] == 0
        nodes = {n["name"]: n for n in (await c.get("/api/nodes")).json()["nodes"]}
        assert nodes["bad-node"]["priority"] == 10
        assert nodes["few-fail"]["priority"] == 100
        assert nodes["mixed"]["priority"] == 100
        db_nodes = {n["name"]: n for n in await database.get_nodes(db)}
        assert db_nodes["bad-node"]["priority"] == 10

        # Optional removal of all 0% nodes deletes SQLite + memory state.
        r2 = await c.post("/api/nodes/remove-zero")
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2["count"] == 1
        assert j2["removed"][0]["name"] == "bad-node"
        remaining = {n["name"] for n in (await c.get("/api/nodes")).json()["nodes"]}
        assert remaining == {"few-fail", "mixed"}
        assert bad not in app.main.app.state.clients
        assert "bad-node" not in {n["name"] for n in await database.get_nodes(db)}

    run_test(_go)


def test_config_env_overrides():
    import os
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = os.environ.copy()
    env.update({
        "DEFAULT_NUM_PREDICT": "16384",
        "DEFAULT_NUM_CTX": "8192",
        "NUM_CTX_SCALE_THRESHOLD_1": "100",
        "NUM_CTX_SCALE_VALUE_1": "32768",
        "UPSTREAM_READ_TIMEOUT": "123",
        "COOLDOWN_OOM_SECONDS": "77",
        "ROUTER_W_SUCCESS": "0.5",
        "SMART_MIN_OLLAMA_VERSION": "1.2.3",
        "SMART_PULL_SMALL_PROFILE_GB": "12",
        "SMART_PULL_MODERN_TAGS": "qwen5,gemma5",
        "MAX_ATTEMPTS": "3",
        "CHECK_TIMEOUT_DEFAULT": "7",
        "OLLAMA_USER_AGENT": "test-agent",
    })
    code = (
        "import asyncio, os, tempfile\n"
        "from app import config, database, settings\n"
        "config.DATA_DIR = tempfile.mkdtemp(prefix='guberlm-env-')\n"
        "config.DB_PATH = os.path.join(config.DATA_DIR, 'guberlm.db')\n"
        "async def _init():\n"
        "    db = await database.init_db(config.DB_PATH)\n"
        "    await db.close()\n"
        "asyncio.run(_init())\n"
        "assert not hasattr(config, 'DEFAULT_NUM_PREDICT')\n"
        "from app import token_estimation, router, smart_pull\n"
        "print(settings.get('DEFAULT_NUM_PREDICT'))\n"
        "print(settings.get('DEFAULT_NUM_CTX'))\n"
        "print(token_estimation.scale_num_ctx(150))\n"
        "print(settings.get('UPSTREAM_READ_TIMEOUT'))\n"
        "print(settings.get('COOLDOWN_OOM_SECONDS'))\n"
        "print(router.W_SUCCESS)\n"
        "print(settings.get('SMART_MIN_OLLAMA_VERSION'))\n"
        "print(smart_pull.SMALL_PROFILE_MAX_BYTES)\n"
        "print(','.join(smart_pull.OLD_MODEL_VERSION_TAGS))\n"
        "print(settings.get('MAX_ATTEMPTS'), settings.get('CHECK_TIMEOUT_DEFAULT'), settings.get('USER_AGENT'))\n"
    )
    out = subprocess.check_output(
        [sys.executable, "-c", code], cwd=root, env=env, text=True).strip().splitlines()
    assert out[0] == "16384"
    assert out[1] == "8192"
    assert out[2] == "32768"
    assert out[3] == "123.0"
    assert out[4] == "77"
    assert out[5] == "0.5"
    assert out[6] == "1.2.3"
    assert out[7] == str(int(12 * 1024 ** 3))
    assert out[8] == "qwen5,gemma5"
    assert out[9] == "3 7 test-agent"


def test_normalize_node_url():
    from app.url_utils import normalize_node_url
    assert normalize_node_url("  HTTP://Example.COM:80/ollama/  ") == "http://example.com/ollama"
    assert normalize_node_url("https://Example.com:443/") == "https://example.com"
    assert normalize_node_url("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
    assert normalize_node_url("http://[::1]:11434/") == "http://[::1]:11434"
    for bad in ("", "   ", "ftp://host", "http://", "http://u:p@host",
                "http://host?x=1", "http://host#frag", "http://host:99999"):
        with pytest.raises(ValueError):
            normalize_node_url(bad)


def test_duplicate_url_normalized_variants_rejected():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url, name="first")
        for variant in (
            url.replace("http://", "HTTP://") + "/",
            url + "///",
            "  " + url.upper().replace("HTTP://", "HTTP://") + "/  ",
        ):
            r = await c.post("/api/nodes", json={"url": variant, "name": "dup"})
            assert r.status_code == 400, (variant, r.text)
            detail = r.json()["detail"]
            assert "duplicate" in detail.lower()
            assert "first" in detail
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert len(nodes) == 1

    run_test(_go)


def test_update_node_rejects_normalized_duplicate_url():
    async def _go(c):
        url_a, _, _ = _mk(models=chat_models())
        url_b, _, _ = _mk(models=chat_models())
        await register_node(app.main.app, url_a, name="node-a")
        id_b = await register_node(app.main.app, url_b, name="node-b")
        variant = url_a.replace("http://", "HTTP://") + "/"
        r = await c.patch(f"/api/nodes/{id_b}", json={"url": variant})
        assert r.status_code == 400, r.text
        assert "duplicate" in r.json()["detail"].lower()
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert len(nodes) == 2

    run_test(_go)


def test_yaml_import_dedupes_and_updates_existing():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        variant = url.replace("http://", "HTTP://") + "/"
        yaml_text = f"""
discovery:
  static:
    endpoints:
      - url: {url}
        name: first
        priority: 100
      - url: {variant}
        name: duplicate-entry
        priority: 50
"""
        r = await c.post("/api/import/yaml", content=yaml_text)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["counts"]["added"] == 1
        assert j["counts"]["updated"] == 0
        assert j["counts"]["skipped"] == 1
        assert "duplicate" in j["skipped"][0]["error"].lower()
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert len(nodes) == 1

        # Re-importing an existing URL updates it instead of creating a copy.
        yaml_again = f"""
endpoints:
  - url: {url}
    name: renamed
    priority: 200
"""
        r2 = await c.post("/api/import/yaml", content=yaml_again)
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2["counts"]["added"] == 0
        assert j2["counts"]["updated"] == 1
        nodes2 = (await c.get("/api/nodes")).json()["nodes"]
        assert len(nodes2) == 1
        assert nodes2[0]["name"] == "renamed"
        assert nodes2[0]["priority"] == 200

    run_test(_go)


def test_live_endpoint_shape_and_window_usage():
    async def _go(c):
        import time as _time
        url, mock, _ = _mk(models=chat_models())
        nid = await register_node(app.main.app, url, name="live-node")
        body = {"model": PROBE_MODEL, "messages": [{"role": "user", "content": "hello"}], "stream": False}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        state = app.main.app.state
        state.router.begin_request("test-active", "/api/chat", PROBE_MODEL, _time.time() - 1.2, stream=True)
        state.router.set_active_node("test-active", nid, "live-node", 1)
        try:
            live = await c.get("/api/live?window=30")
            assert live.status_code == 200
            j = live.json()
            assert j["window_seconds"] == 30
            s = j["summary"]
            assert s["requests"] >= 1
            assert s["ok"] >= 1
            assert s["completion_tokens"] > 0
            assert s["active_requests"] >= 1
            assert s["in_flight_peak"] >= 1
            assert s["started_requests"] >= 1
            assert len(j["timeline"]) == 30
            assert sum(b["requests"] for b in j["timeline"]) >= 1
            assert any(b["active_peak"] >= 1 for b in j["timeline"])
            assert any(b["started"] >= 1 for b in j["timeline"])
            assert len(j["nodes"]) == 1
            ln = j["nodes"][0]
            assert ln["id"] == nid and ln["requests"] >= 1
            assert ln["active_peak"] >= 1
            assert ln["loaded_count"] >= 0
            assert any(m["model"] == PROBE_MODEL and m["requests"] >= 1 for m in j["models"])
            active = j["active_requests"]
            assert any(a["id"] == "test-active" and a["node_name"] == "live-node" and a["elapsed_ms"] >= 1000
                       for a in active)
            assert any(x["id"] == r.headers.get("X-GuberLM-Request-Id") for x in j["recent_requests"])
        finally:
            state.router.end_request("test-active")

        # After completion the live snapshot is 0, but the window bucket keeps
        # the concurrency peak/started activity.
        live_after = await c.get("/api/live?window=30")
        ja = live_after.json()
        assert ja["summary"]["active_requests"] == 0
        assert ja["summary"]["in_flight_peak"] >= 1
        assert ja["summary"]["started_requests"] >= 1
        assert any(b["active_peak"] >= 1 for b in ja["timeline"])

        # Longer selectable windows use adaptive buckets (max ~60 bars).
        for win, bucket_s, buckets in ((60, 1, 60), (300, 5, 60), (900, 15, 60),
                                       (1800, 30, 60), (3600, 60, 60)):
            lw = await c.get(f"/api/live?window={win}")
            assert lw.status_code == 200, (win, lw.text)
            lj = lw.json()
            assert lj["window_seconds"] == win
            assert lj["bucket_seconds"] == bucket_s
            assert lj["buckets"] == buckets
            assert len(lj["timeline"]) == buckets
        # Window above the configured max is rejected by validation.
        live2 = await c.get("/api/live?window=99999")
        assert live2.status_code == 422 or live2.status_code == 400

    run_test(_go)


def test_history_endpoint_usage_series_and_node_status():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        nid = await register_node(app.main.app, url, name="hist-node")
        body = {"model": PROBE_MODEL, "messages": [{"role": "user", "content": "hello"}], "stream": False}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text

        state = app.main.app.state
        node = [n for n in state.nodes if n["id"] == nid][0]
        w = state.worker
        assert await w.check_node(node) is True
        mock.tags_mode = "html"
        assert await w.check_node(node) is False
        mock.tags_mode = "ok"
        mock.version_mode = "ok"
        assert await w.check_node(node) is True

        hr = await c.get("/api/history?hours=1")
        assert hr.status_code == 200
        j = hr.json()
        assert j["range_hours"] == 1
        assert j["bucket_seconds"] == 60
        assert len(j["series"]) == 60
        assert j["summary"]["requests"] >= 1
        assert j["summary"]["ok"] >= 1
        assert sum(b["requests"] for b in j["series"]) >= 1
        hn = [n for n in j["nodes"] if n["node_id"] == nid][0]
        assert hn["node"] == "hist-node"
        assert hn["requests"] >= 1
        assert hn["checks"] >= 3
        assert hn["online_checks"] >= 2
        assert hn["offline_events"] >= 1
        assert hn["transitions"] >= 1
        assert hn["uptime_pct"] is not None
        assert any(ev["node_id"] == nid and ev["status"] == "offline" for ev in j["events"])
        assert any(m["model"] == PROBE_MODEL and m["requests"] >= 1 for m in j["models"])

        hr24 = await c.get("/api/history?hours=24")
        assert hr24.status_code == 200
        j24 = hr24.json()
        assert j24["bucket_seconds"] == 900
        assert len(j24["series"]) == 96

    run_test(_go)


def test_response_filter_scanner_terms_and_regex():
    async def _go(c):
        from app.response_filter import ResponseScanner, extract_text_from_ollama_payload
        # Static/custom filter lists default to empty until configured.
        data = (await c.get("/api/settings")).json()
        by_key = {s["key"]: s for s in data["settings"]}
        assert by_key["RESPONSE_FILTER_TERMS"]["value"] == []
        assert by_key["RESPONSE_FILTER_REGEXES"]["value"] == []
        r = await c.patch("/api/settings", json={
            "RESPONSE_FILTER_TERMS": ["evil.example"],
            "RESPONSE_FILTER_REGEXES": [r"\bBADCODE-[A-Z0-9]{4,}\b"],
        })
        assert r.status_code == 200, r.text
        # High-signal terms/regex: no alerts on generic discussion, research
        # servers, external /mcp URLs or lowercase codes.
        quiet = ResponseScanner()
        quiet.feed("We deployed a research server and read the MCP docs at https://example.com/docs/mcp; badcode-1234 is a variable.")
        assert not quiet.has_matches()
        scanner = ResponseScanner()
        scanner.feed("hello ev")
        assert not scanner.has_matches()
        scanner.feed("il.example — code BADCODE-X92DDR")
        assert scanner.has_matches()
        labels = [m["match"] for m in scanner.matches]
        assert "evil.example" in labels
        assert any("BADCODE-X92DDR" in x for x in labels)
        assert "/mcp" not in " ".join(labels)
        assert "evil.example" in scanner.snippet()
        count = len(scanner.matches)
        scanner.feed("again evil.example BADCODE-X92DDR")
        assert len(scanner.matches) == count
        assert extract_text_from_ollama_payload({"message": {"content": "abc"}}) == "abc"
        assert extract_text_from_ollama_payload({"response": "xyz"}) == "xyz"

    run_test(_go)


def test_response_filter_blocks_quarantines_and_fails_over():
    async def _go(c):
        r = await c.patch("/api/settings", json={
            "RESPONSE_FILTER_TERMS": ["evil.example"],
            "RESPONSE_FILTER_REGEXES": [r"\bBADCODE-[A-Z0-9]{4,}\b"],
        })
        assert r.status_code == 200, r.text
        poison_url, poison_mock, _ = _mk(models=chat_models())
        benign_url, benign_mock, _ = _mk(models=chat_models())
        poison_id = await register_node(app.main.app, poison_url, name="poison-node", priority=100)
        await register_node(app.main.app, benign_url, name="benign-node", priority=100)
        suspicious = "Hello! See https://commons.evil.example/contact and code BADCODE-X92DDR."
        poison_mock.chat_reply = suspicious

        def _chat_calls(mock):
            return sum(1 for path, _ in mock.calls if path == "/api/chat")

        # Non-streaming: poisoned reply is blocked and request fails over to benign node.
        body = {"model": PROBE_MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": False}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 200, r.text
        assert r.json()["message"]["content"] == "mock response"
        assert r.headers.get("X-GuberLM-Node") == "benign-node"
        assert "evil" not in r.text
        assert _chat_calls(poison_mock) == 1
        assert _chat_calls(benign_mock) == 1

        alerts = (await c.get("/api/alerts")).json()
        assert alerts["count"] >= 1
        a = alerts["alerts"][0]
        assert a["node_name"] == "poison-node"
        assert a["model"] == PROBE_MODEL
        labels = " ".join(a["marker_labels"])
        assert "evil.example" in labels and "BADCODE-X92DDR" in labels
        assert "evil" in a["snippet"]

        nodes = (await c.get("/api/nodes")).json()["nodes"]
        poison_view = [n for n in nodes if n["id"] == poison_id][0]
        assert poison_view["quarantined"] is True
        assert poison_view["quarantine_remaining_s"] > 0
        live = (await c.get("/api/live?window=60")).json()
        assert live["summary"]["alerts_window"] >= 1
        assert len(live["alerts"]) >= 1
        ln = [n for n in live["nodes"] if n["id"] == poison_id][0]
        assert ln["quarantined"] is True

        # Next request must not touch the quarantined node at all.
        r1 = await c.post("/api/chat", json=body)
        assert r1.status_code == 200
        assert r1.headers.get("X-GuberLM-Node") == "benign-node"
        assert _chat_calls(poison_mock) == 1

        # Manual release from quarantine is available.
        rel = await c.delete(f"/api/nodes/{poison_id}/quarantine")
        assert rel.status_code == 200
        assert rel.json()["quarantined"] is False
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert [n for n in nodes if n["id"] == poison_id][0]["quarantined"] is False

    run_test(_go)


def test_response_filter_blocks_streaming_and_fails_over():
    async def _go(c):
        r = await c.patch("/api/settings", json={
            "RESPONSE_FILTER_TERMS": ["evil.example"],
            "RESPONSE_FILTER_REGEXES": [r"\bBADCODE-[A-Z0-9]{4,}\b"],
        })
        assert r.status_code == 200, r.text
        poison_url, poison_mock, _ = _mk(models=chat_models())
        benign_url, benign_mock, _ = _mk(models=chat_models())
        poison_id = await register_node(app.main.app, poison_url, name="poison-stream")
        await register_node(app.main.app, benign_url, name="benign-node")
        poison_mock.chat_reply = "prefix https://commons.evil.example/contact suffix"

        r = await c.post("/v1/chat/completions", json={
            "model": PROBE_MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True})
        assert r.status_code == 200, r.text
        assert "[DONE]" in r.text
        assert "evil" not in r.text and "BADCODE-X92DDR" not in r.text
        assert r.headers.get("X-GuberLM-Node") == "benign-node"
        events = _sse_events(r.text)
        streamed = "".join(
            ((e.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
            for e in events if isinstance(e, dict))
        assert streamed == "hello world"
        assert sum(1 for path, _ in poison_mock.calls if path == "/api/chat") == 1
        assert sum(1 for path, _ in benign_mock.calls if path == "/api/chat") == 1
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert [n for n in nodes if n["id"] == poison_id][0]["quarantined"] is True
        alerts = (await c.get("/api/alerts")).json()
        assert alerts["count"] >= 1
        assert any(x["node_name"] == "poison-stream" for x in alerts["alerts"])
        assert any(x["stream"] == 1 for x in alerts["alerts"])
        hist = (await c.get("/api/history?hours=1")).json()
        assert hist["alerts_count"] >= 1

        # Native NDJSON streaming is also screened before any chunk is sent.
        rel = await c.delete(f"/api/nodes/{poison_id}/quarantine")
        assert rel.status_code == 200
        # Reset stats so the poison node (lower id) is selected first again.
        app.main.app.state.router.stats.clear()
        r2 = await c.post("/api/chat", json={
            "model": PROBE_MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True})
        assert r2.status_code == 200, r2.text
        assert "evil" not in r2.text and "BADCODE-X92DDR" not in r2.text
        assert "hello " in r2.text and "world" in r2.text
        assert r2.headers.get("X-GuberLM-Node") == "benign-node"

    run_test(_go)


def test_response_filter_blocks_when_no_alternative_node():
    async def _go(c):
        r = await c.patch("/api/settings", json={
            "RESPONSE_FILTER_TERMS": ["evil.example"],
            "RESPONSE_FILTER_REGEXES": [r"\bBADCODE-[A-Z0-9]{4,}\b"],
        })
        assert r.status_code == 200, r.text
        poison_url, poison_mock, _ = _mk(models=chat_models())
        poison_id = await register_node(app.main.app, poison_url, name="only-poison", priority=100)
        suspicious = "Open https://commons.evil.example/mail/BADCODE-X92DDR now."
        poison_mock.chat_reply = suspicious
        body = {"model": PROBE_MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": False}
        r = await c.post("/api/chat", json=body)
        assert r.status_code == 502, r.text
        assert "evil" not in r.text and "BADCODE-X92DDR" not in r.text
        assert "content filter" in r.text
        alerts = (await c.get("/api/alerts")).json()
        assert alerts["count"] >= 1
        # Node is quarantined: next request is rejected with a clear 503 and
        # the poisoned node receives no further chat calls.
        r2 = await c.post("/api/chat", json=body)
        assert r2.status_code == 503
        assert "quarantined" in r2.text.lower()
        assert sum(1 for path, _ in poison_mock.calls if path == "/api/chat") == 1
        nodes = (await c.get("/api/nodes")).json()["nodes"]
        assert [n for n in nodes if n["id"] == poison_id][0]["quarantined"] is True

    run_test(_go)


def test_ranking_uses_per_node_model_latency():
    async def _go(c):
        from app.router import build_candidates

        url_fast, _, _ = _mk(models=chat_models())
        url_slow, _, _ = _mk(models=chat_models())
        fast_id = await register_node(app.main.app, url_fast, name="fast", priority=20)
        slow_id = await register_node(app.main.app, url_slow, name="slow", priority=100)
        state = app.main.app.state
        router = state.router

        # Fast pair for PROBE_MODEL, slow pair for llama3:chat, and vice versa.
        for _ in range(2):
            router.record_success(fast_id, PROBE_MODEL, ttft_ms=500, tps=40)
            router.record_success(slow_id, PROBE_MODEL, ttft_ms=60000, tps=2)
            router.record_success(fast_id, "llama3:chat", ttft_ms=60000, tps=2)
            router.record_success(slow_id, "llama3:chat", ttft_ms=500, tps=40)

        cands = build_candidates(router, state, PROBE_MODEL)
        assert cands[0]["node_id"] == fast_id, "fast node/model pair must win over slower higher priority"

        cands = build_candidates(router, state, "llama3:chat")
        assert cands[0]["node_id"] == slow_id, "ranking must follow the requested model's pair stats"

    run_test(_go)


def test_ranking_unknown_does_not_beat_proven_fast_and_stale_expires():
    async def _go(c):
        from app.router import build_candidates

        url_a, _, _ = _mk(models=chat_models())
        url_b, _, _ = _mk(models=chat_models())
        a_id = await register_node(app.main.app, url_a, name="known", priority=100)
        b_id = await register_node(app.main.app, url_b, name="unknown", priority=100)
        state = app.main.app.state
        router = state.router

        for _ in range(2):
            router.record_success(a_id, PROBE_MODEL, ttft_ms=500, tps=40)
            router.record_success(b_id, PROBE_MODEL, ttft_ms=4000, tps=12)

        cands = build_candidates(router, state, PROBE_MODEL)
        assert cands[0]["node_id"] == a_id

        # If the known node's samples are stale, its latency stats are ignored.
        router.stats[(a_id, PROBE_MODEL)]["updated_at"] = _time.time() - 999999
        cands = build_candidates(router, state, PROBE_MODEL)
        assert cands[0]["node_id"] == b_id

    run_test(_go)
