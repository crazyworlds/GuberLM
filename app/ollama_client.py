import httpx
from . import settings


def default_timeout():
    """Timeout for upstream inference calls, read dynamically from settings."""
    return httpx.Timeout(
        connect=settings.get("UPSTREAM_CONNECT_TIMEOUT"),
        read=settings.get("UPSTREAM_READ_TIMEOUT"),
        write=settings.get("UPSTREAM_WRITE_TIMEOUT"),
        pool=settings.get("UPSTREAM_POOL_TIMEOUT"),
    )


def make_client(node):
    if settings.get("OLLAMA_TLS_VERIFY"):
        # Global verification enabled: honor the per-node setting.
        verify = not bool(node.get("insecure_skip_verify", 0))
    else:
        # Default: outbound TLS verification disabled globally (verify=False).
        verify = False
    headers = {"User-Agent": settings.get("USER_AGENT")}
    api_key = node.get("api_key")
    if api_key is not None and str(api_key).strip():
        headers["Authorization"] = f"Bearer {str(api_key).strip()}"
    limits = httpx.Limits(
        max_connections=settings.get("HTTPX_MAX_CONNECTIONS"),
        max_keepalive_connections=settings.get("HTTPX_MAX_KEEPALIVE_CONNECTIONS"),
        keepalive_expiry=settings.get("HTTPX_KEEPALIVE_EXPIRY"),
    )
    return httpx.AsyncClient(
        base_url=node["url"].rstrip("/"),
        timeout=default_timeout(),
        verify=verify,
        follow_redirects=True,
        headers=headers,
        limits=limits,
    )

def get_persistent_client(state, node):
    """Return (client, should_close), reusing the per-node persistent client.

    Clients stored on state.clients are shared across requests and must not be
    closed by callers. When no shared map exists, a temporary client is created.
    """
    clients = getattr(state, "clients", None)
    node_id = node.get("id")
    if isinstance(clients, dict) and node_id is not None:
        client = clients.get(node_id)
        if client is None:
            client = make_client(node)
            clients[node_id] = client
        return client, False
    return make_client(node), True


def describe_error(exc):
    """Readable error text, including the upstream response body when present."""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        body = ""
        try:
            body = exc.response.text.strip()
        except Exception:
            body = ""
        if body:
            try:
                obj = exc.response.json()
                if isinstance(obj, dict):
                    err = obj.get("error")
                    if isinstance(err, str) and err.strip():
                        body = err.strip()
                    elif isinstance(err, dict) and err.get("message"):
                        body = str(err["message"]).strip()
            except Exception:
                pass
            return f"HTTP {exc.response.status_code}: {body[:400]}"
    text = str(exc).strip()
    return text or type(exc).__name__


def _parse_json(r, path):
    try:
        return r.json()
    except Exception as exc:
        raise ValueError(f"{path} did not return valid JSON: {exc}") from exc


def _timeout_kwargs(timeout):
    return {} if timeout is None else {"timeout": timeout}


async def version(client, timeout=None):
    r = await client.get("/api/version", **_timeout_kwargs(timeout))
    r.raise_for_status()
    data = _parse_json(r, "/api/version")
    if not isinstance(data, dict):
        raise ValueError("/api/version must return a JSON object")
    v = data.get("version")
    if not isinstance(v, str) or not v.strip():
        raise ValueError("/api/version must contain a non-empty 'version' string")
    return data


async def tags(client, timeout=None):
    r = await client.get("/api/tags", **_timeout_kwargs(timeout))
    r.raise_for_status()
    data = _parse_json(r, "/api/tags")
    if not isinstance(data, dict):
        raise ValueError("/api/tags must return a JSON object")
    if not isinstance(data.get("models"), list):
        raise ValueError("/api/tags must contain a 'models' list")
    return data

async def ps(client, timeout=None):
    r = await client.get("/api/ps", **_timeout_kwargs(timeout))
    r.raise_for_status()
    return r.json()

async def show(client, model, timeout=None):
    payload = model if isinstance(model, dict) else {"model": model}
    r = await client.post("/api/show", json=payload,
                          **_timeout_kwargs(timeout))
    r.raise_for_status()
    return r.json()

async def chat(client, payload):
    r = await client.post("/api/chat", json=payload)
    r.raise_for_status()
    return r.json()

async def generate(client, payload):
    r = await client.post("/api/generate", json=payload)
    r.raise_for_status()
    return r.json()

async def pull_lines(client, model):
    """Stream /api/pull NDJSON lines, yielding parsed dicts."""
    payload = {"model": model, "stream": True}
    async with client.stream("POST", "/api/pull", json=payload) as r:
        r.raise_for_status()
        async for line in r.aiter_lines():
            line = line.strip()
            if not line:
                continue
            import json
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                yield {"status": line, "error": None}

async def delete(client, model):
    r = await client.request("DELETE", "/api/delete", json={"model": model})
    r.raise_for_status()
    return r.json()