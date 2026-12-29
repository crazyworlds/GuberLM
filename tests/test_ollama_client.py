import asyncio
import os
import ssl
import tempfile

from app import config, database, ollama_client


def _verify_mode(client):
    return client._transport._pool._ssl_context.verify_mode


def _load_db_defaults():
    async def _go():
        directory = tempfile.mkdtemp(prefix="ollabrain-test-")
        config.DATA_DIR = directory
        config.DB_PATH = os.path.join(directory, "ollabrain.db")
        db = await database.init_db(config.DB_PATH)
        await db.close()

    asyncio.run(_go())


def _make(node):
    async def _go():
        client = ollama_client.make_client(node)
        try:
            return _verify_mode(client)
        finally:
            await client.aclose()

    return asyncio.run(_go())


def test_make_client_global_verify_disabled_by_default(monkeypatch):
    _load_db_defaults()
    monkeypatch.setenv("OLLAMA_TLS_VERIFY", "false")
    # Even nodes that request verification stay insecure with the default.
    assert _make({"url": "https://node.test:11434", "insecure_skip_verify": 0}) == ssl.CERT_NONE
    assert _make({"url": "https://node.test:11434", "insecure_skip_verify": 1}) == ssl.CERT_NONE


def test_make_client_global_verify_enabled_honors_node_flag(monkeypatch):
    _load_db_defaults()
    monkeypatch.setenv("OLLAMA_TLS_VERIFY", "true")
    assert _make({"url": "https://node.test:11434", "insecure_skip_verify": 0}) == ssl.CERT_REQUIRED
    assert _make({"url": "https://node.test:11434", "insecure_skip_verify": 1}) == ssl.CERT_NONE
    assert _make({"url": "https://node.test:11434"}) == ssl.CERT_REQUIRED
