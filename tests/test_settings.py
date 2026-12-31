"""Tests for DB-backed runtime settings and the /api/settings API."""

import asyncio
import json
import os
import tempfile

import pytest
from httpx import ASGITransport, AsyncClient

import app.main
from tests.conftest import PROBE_MODEL, chat_models, register_node, start_live_mock

MOCK_SERVERS = []


@pytest.fixture(autouse=True)
def _shutdown_mocks():
    yield
    for server in MOCK_SERVERS:
        try:
            server.should_exit = True
        except Exception:
            pass
    MOCK_SERVERS.clear()


def _mk(models=None):
    url, mock, server = start_live_mock(models=models)
    MOCK_SERVERS.append(server)
    return url, mock, server


def _run_test(body, data_dir=None):
    async def _go():
        from app import config

        directory = data_dir or tempfile.mkdtemp(prefix="guberlm-test-")
        config.DATA_DIR = directory
        config.DB_PATH = os.path.join(directory, "guberlm.db")
        async with app.main.lifespan(app.main.app):
            transport = ASGITransport(app=app.main.app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                return await body(client)

    return asyncio.run(_go())


def test_settings_get_lists_metadata_and_defaults():
    async def _go(c):
        r = await c.get("/api/settings")
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["groups"]
        by_key = {s["key"]: s for s in data["settings"]}
        assert "MAX_ATTEMPTS" in by_key
        assert "RESPONSE_FILTER_REGEXES" in by_key
        # Bootstrap-only knobs must not be exposed as editable settings.
        for forbidden in ("DB_PATH", "DATA_DIR", "HOST", "PORT"):
            assert forbidden not in by_key
        # Secret settings are exposed masked.
        assert by_key["GUBERLM_API_KEY"]["secret"] is True
        assert by_key["GUBERLM_API_KEY"]["value"] == ""
        assert by_key["GUBERLM_API_KEY"]["advanced"] is False
        assert by_key["SQLITE_SYNCHRONOUS"]["choices"] == [
            "OFF", "NORMAL", "FULL", "EXTRA"]
        # Tuning-only parameters are flagged for the dedicated UI tab.
        assert by_key["SQLITE_SYNCHRONOUS"]["advanced"] is True
        assert by_key["EWMA_ALPHA"]["advanced"] is True
        assert by_key["MAX_ATTEMPTS"]["advanced"] is False
        s = by_key["MAX_ATTEMPTS"]
        assert s["type"] == "int"
        assert s["value"] == 5
        assert s["source"] == "default"
        assert s["default"] == 5
        assert s["min"] == 1 and s["max"] == 100
        user_agent = by_key["USER_AGENT"]
        assert user_agent["apply_clients"] is True
        assert isinstance(by_key["RESPONSE_FILTER_TERMS"]["value"], list)

    _run_test(_go)


def test_settings_patch_persists_and_applies_hot():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        await register_node(app.main.app, url, name="mock-node")

        r = await c.patch("/api/settings", json={
            "DEFAULT_NUM_PREDICT": 1234,
            "STRIP_THINK_BLOCKS": True,
            "RESPONSE_FILTER_TERMS": ["evil.example", "bad-term"],
            "MAX_ATTEMPTS": 3,
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert set(data["changed"]) == {
            "DEFAULT_NUM_PREDICT", "STRIP_THINK_BLOCKS",
            "RESPONSE_FILTER_TERMS", "MAX_ATTEMPTS",
        }
        by_key = {s["key"]: s for s in data["settings"]}
        assert by_key["DEFAULT_NUM_PREDICT"]["value"] == 1234
        assert by_key["DEFAULT_NUM_PREDICT"]["source"] == "db"
        assert by_key["RESPONSE_FILTER_TERMS"]["value"] == ["evil.example", "bad-term"]

        # Stored in SQLite.
        cur = await app.main.app.state.db.execute(
            "SELECT key, value_json FROM app_settings")
        rows = {r["key"]: r["value_json"] for r in await cur.fetchall()}
        assert rows["DEFAULT_NUM_PREDICT"] == "1234"

        # Hot-applied to the next chat request.
        r = await c.post("/api/chat", json={
            "model": PROBE_MODEL, "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r.status_code == 200, r.text
        chats = [b for path, b in mock.calls if path == "/api/chat"]
        assert chats and chats[-1]["options"]["num_predict"] == 1234

        from app.response_filter import ResponseScanner
        scanner = ResponseScanner()
        assert scanner.terms == ["evil.example", "bad-term"]

    _run_test(_go)


def test_settings_validation_rejects_bad_values():
    async def _go(c):
        bad_payloads = [
            {"MAX_ATTEMPTS": 0},
            {"MAX_ATTEMPTS": 1000},
            {"MAX_ATTEMPTS": "not-a-number"},
            {"MAX_ATTEMPTS": True},
            {"ROUTER_W_SUCCESS": 1.5},
            {"UNKNOWN_KEY": 1},
            {"USER_AGENT": ""},
            {"USER_AGENT": "x" * 600},
            {"RESPONSE_FILTER_REGEXES": ["(unclosed"]},
            {"RESPONSE_FILTER_TERMS": "not-a-list"},
            {"CHECK_INTERVAL_MIN": 100, "CHECK_INTERVAL_MAX": 10},
            {"HISTORY_DEFAULT_HOURS": 500, "HISTORY_MAX_HOURS": 100},
            {"SQLITE_SYNCHRONOUS": "BOGUS"},
            {"LOG_LEVEL": "LOUD"},
            {"EWMA_ALPHA": 0},
            {"FALLBACK_LIMIT_REDUCTION_RATIO": 1.5},
        ]
        for payload in bad_payloads:
            r = await c.patch("/api/settings", json=payload)
            assert r.status_code == 400, (payload, r.status_code, r.text)

        # No rejected update was persisted.
        cur = await app.main.app.state.db.execute("SELECT COUNT(*) FROM app_settings")
        row = await cur.fetchone()
        assert int(row[0]) == 0

        # Cross-field constraint can also be violated by a DB reset to fallback.
        ok = await c.patch("/api/settings", json={"CHECK_INTERVAL_MIN": 50})
        assert ok.status_code == 200
        r = await c.patch("/api/settings", json={"CHECK_INTERVAL_MAX": 20})
        assert r.status_code == 400
        assert "CHECK_INTERVAL_MAX" in r.json()["detail"]

    _run_test(_go)


def test_settings_reset_to_fallback():
    async def _go(c):
        r = await c.patch("/api/settings", json={"RETENTION_DAYS": 3})
        assert r.status_code == 200
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["RETENTION_DAYS"]["value"] == 3
        assert by_key["RETENTION_DAYS"]["source"] == "db"

        r = await c.patch("/api/settings", json={"RETENTION_DAYS": None})
        assert r.status_code == 200
        data = r.json()
        assert "RETENTION_DAYS" in data["changed"]
        by_key = {s["key"]: s for s in data["settings"]}
        assert by_key["RETENTION_DAYS"]["value"] == 7
        assert by_key["RETENTION_DAYS"]["source"] == "default"
        cur = await app.main.app.state.db.execute(
            "SELECT COUNT(*) FROM app_settings WHERE key = 'RETENTION_DAYS'")
        assert int((await cur.fetchone())[0]) == 0

    _run_test(_go)


def test_settings_persist_across_restart():
    directory = tempfile.mkdtemp(prefix="guberlm-test-")

    async def _write(c):
        r = await c.patch("/api/settings", json={
            "COOLDOWN_OOM_SECONDS": 42,
            "SMART_PULL_MODERN_TAGS": ["qwen9", "gemma9"],
        })
        assert r.status_code == 200, r.text

    _run_test(_write, data_dir=directory)

    async def _read(c):
        r = await c.get("/api/settings")
        assert r.status_code == 200
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["COOLDOWN_OOM_SECONDS"]["value"] == 42
        assert by_key["COOLDOWN_OOM_SECONDS"]["source"] == "db"
        assert by_key["SMART_PULL_MODERN_TAGS"]["value"] == ["qwen9", "gemma9"]

    _run_test(_read, data_dir=directory)


def test_settings_client_affecting_change_rebuilds_clients():
    async def _go(c):
        url, mock, _ = _mk(models=chat_models())
        nid = await register_node(app.main.app, url, name="mock-node")
        state = app.main.app.state
        old_client = state.clients[nid]

        r = await c.patch("/api/settings", json={"USER_AGENT": "custom-agent/9.9"})
        assert r.status_code == 200, r.text
        assert "USER_AGENT" in r.json()["changed"]

        new_client = state.clients[nid]
        assert new_client is not old_client
        assert new_client.headers.get("User-Agent") == "custom-agent/9.9"
        # Old client is retired in background, not closed synchronously.
        assert getattr(state, "retire_tasks", None)

        # The rebuilt client is used for the next upstream request.
        r = await c.post("/api/chat", json={
            "model": PROBE_MODEL, "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert r.status_code == 200, r.text

    _run_test(_go)


def test_settings_partial_update_keeps_other_overrides():
    async def _go(c):
        r = await c.patch("/api/settings", json={"MAX_ATTEMPTS": 7})
        assert r.status_code == 200
        r = await c.patch("/api/settings", json={"RETENTION_DAYS": 5})
        assert r.status_code == 200
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["MAX_ATTEMPTS"]["value"] == 7
        assert by_key["MAX_ATTEMPTS"]["source"] == "db"
        assert by_key["RETENTION_DAYS"]["value"] == 5
        assert by_key["RETENTION_DAYS"]["source"] == "db"

    _run_test(_go)


def test_settings_sqlite_pragmas_and_restart_flag():
    async def _go(c):
        r = await c.patch("/api/settings", json={
            "SQLITE_BUSY_TIMEOUT_MS": 7000,
            "SQLITE_SYNCHRONOUS": "full",
        })
        assert r.status_code == 200, r.text
        data = r.json()
        by_key = {s["key"]: s for s in data["settings"]}
        assert by_key["SQLITE_SYNCHRONOUS"]["value"] == "FULL"
        assert by_key["SQLITE_SYNCHRONOUS"]["source"] == "db"
        assert by_key["SQLITE_BUSY_TIMEOUT_MS"]["value"] == 7000

        db = app.main.app.state.db
        cur = await db.execute("PRAGMA busy_timeout")
        assert int((await cur.fetchone())[0]) == 7000
        cur = await db.execute("PRAGMA synchronous")
        assert int((await cur.fetchone())[0]) == 2  # FULL

        r = await c.patch("/api/settings", json={"SQLITE_READ_POOL_SIZE": 3})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["restart_required"] == ["SQLITE_READ_POOL_SIZE"]
        by_key = {s["key"]: s for s in data["settings"]}
        assert by_key["SQLITE_READ_POOL_SIZE"]["restart_required"] is True
        assert by_key["SQLITE_READ_POOL_SIZE"]["value"] == 3

        r = await c.patch("/api/settings", json={"SQLITE_SYNCHRONOUS": "BOGUS"})
        assert r.status_code == 400

    _run_test(_go)


def test_settings_api_key_db_auth_masking_and_bootstrap():
    async def _go(c):
        from app import config

        r = await c.patch("/api/settings", json={"GUBERLM_API_KEY": "db-secret-123"})
        assert r.status_code == 200, r.text
        assert "db-secret-123" not in r.text
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["GUBERLM_API_KEY"]["secret"] is True
        assert by_key["GUBERLM_API_KEY"]["value"] == ""
        assert by_key["GUBERLM_API_KEY"]["has_value"] is True
        assert by_key["GUBERLM_API_KEY"]["source"] == "db"

        # Auth now enforced by the DB key.
        denied = await c.get("/api/settings")
        assert denied.status_code == 401
        auth = {"Authorization": "Bearer db-secret-123"}
        allowed = await c.get("/api/settings", headers=auth)
        assert allowed.status_code == 200
        assert "db-secret-123" not in allowed.text

        # History never leaks the secret.
        hist = await c.get("/api/settings/history", headers=auth)
        assert hist.status_code == 200
        assert "db-secret-123" not in hist.text
        entry = [h for h in hist.json()["history"]
                 if h["key"] == "GUBERLM_API_KEY"][0]
        assert entry["new_value"] == "••••"

        # Export excludes secrets unless requested explicitly.
        exp = await c.get("/api/export/settings", headers=auth)
        assert exp.status_code == 200
        assert "GUBERLM_API_KEY" not in exp.json()["settings"]
        exp_secret = await c.get(
            "/api/export/settings?include_secrets=true", headers=auth)
        assert exp_secret.json()["settings"]["GUBERLM_API_KEY"] == "db-secret-123"

        # Env bootstrap key remains accepted alongside the DB key.
        old_env = config.GUBERLM_API_KEY
        config.GUBERLM_API_KEY = "env-bootstrap-key"
        try:
            r_db = await c.get("/api/settings", headers=auth)
            assert r_db.status_code == 200
            r_env = await c.get("/api/settings", headers={
                "X-API-Key": "env-bootstrap-key"})
            assert r_env.status_code == 200
        finally:
            config.GUBERLM_API_KEY = old_env

        # Reset removes the DB override (fallback env, empty in tests).
        r = await c.patch("/api/settings", json={"GUBERLM_API_KEY": None},
                          headers=auth)
        assert r.status_code == 200
        assert (await c.get("/api/settings")).status_code == 200

        # Explicit empty DB override disables DB auth when no env key is set.
        r = await c.patch("/api/settings", json={"GUBERLM_API_KEY": "second-key"})
        assert r.status_code == 200
        assert (await c.get("/api/settings")).status_code == 401
        r = await c.patch("/api/settings", json={"GUBERLM_API_KEY": ""},
                          headers={"Authorization": "Bearer second-key"})
        assert r.status_code == 200, r.text
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["GUBERLM_API_KEY"]["has_value"] is False
        assert (await c.get("/api/settings")).status_code == 200

    _run_test(_go)


def test_settings_hardcoded_knobs_and_api_limits():
    async def _go(c):
        r = await c.patch("/api/settings", json={
            "PULL_CONCURRENCY": 2,
            "IMPORT_CONCURRENCY": 3,
            "ZERO_SUCCESS_FAILURE_THRESHOLD": 5,
            "EWMA_ALPHA": 0.5,
            "FALLBACK_LIMIT_REDUCTION_RATIO": 0.25,
            "TOKEN_CHARS_PER_TOKEN": 2.0,
            "IMAGE_TOKEN_ESTIMATE": 512,
            "LOG_LEVEL": "debug",
            "API_REQUESTS_MAX_LIMIT": 10,
            "API_ALERTS_MAX_LIMIT": 12,
        })
        assert r.status_code == 200, r.text
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["LOG_LEVEL"]["value"] == "DEBUG"
        assert by_key["PULL_CONCURRENCY"]["value"] == 2

        # API limits are enforced dynamically without restart.
        assert (await c.get("/api/requests?limit=11")).status_code == 422
        assert (await c.get("/api/requests?limit=10")).status_code == 200
        assert (await c.get("/api/alerts?limit=13")).status_code == 422
        assert (await c.get("/api/alerts?limit=12")).status_code == 200

        # Hot-applied tuning knobs.
        from app.router import Router
        router = Router()
        router.record_success(1, "m", ttft_ms=10, tps=10)
        router.record_success(1, "m", ttft_ms=20, tps=20)
        st = router.stats[(1, "m")]
        assert abs(st["ttft"] - 15.0) < 1e-6
        assert abs(st["tps"] - 15.0) < 1e-6

        from app.token_estimation import estimate_tokens
        msg = [{"role": "user", "content": "x" * 100}]
        est = estimate_tokens(msg)
        assert est >= 50  # 100 chars / 2 chars-per-token + 4 overhead
        img = [{"role": "user", "content": [{"type": "image_url"}]}]
        assert estimate_tokens(img) >= 512

        logger_level = __import__("logging").getLogger().level
        assert logger_level == __import__("logging").DEBUG

    _run_test(_go)


def test_settings_audit_version_export_import():
    async def _go(c):
        initial = (await c.get("/api/settings")).json()
        assert initial["version"] == 0

        r = await c.patch("/api/settings", json={
            "MAX_ATTEMPTS": 7, "RETENTION_DAYS": 5})
        assert r.status_code == 200, r.text
        data = r.json()
        v1 = data["version"]
        assert v1 >= 2

        hist = (await c.get("/api/settings/history")).json()
        assert hist["version"] == v1
        keys = {h["key"]: h for h in hist["history"]}
        assert keys["MAX_ATTEMPTS"]["old_value"] is None
        assert keys["MAX_ATTEMPTS"]["new_value"] == 7
        assert keys["MAX_ATTEMPTS"]["changed_at"] is not None

        # Reset logs an audit entry with null new value.
        r = await c.patch("/api/settings", json={"MAX_ATTEMPTS": None})
        assert r.status_code == 200
        hist = (await c.get("/api/settings/history")).json()
        top = hist["history"][0]
        assert top["key"] == "MAX_ATTEMPTS"
        assert top["old_value"] == 7
        assert top["new_value"] is None
        assert hist["version"] > v1

        # Export contains only current DB overrides.
        exp = (await c.get("/api/export/settings")).json()
        assert exp["kind"] == "settings"
        assert exp["settings"] == {"RETENTION_DAYS": 5}

        # Import merges overrides and validates atomically.
        payload = {
            "app": "guberlm", "kind": "settings",
            "settings": {"MAX_ATTEMPTS": 4, "COOLDOWN_OOM_SECONDS": 11},
        }
        r = await c.post("/api/import/settings", json=payload)
        assert r.status_code == 200, r.text
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["MAX_ATTEMPTS"]["value"] == 4
        assert by_key["COOLDOWN_OOM_SECONDS"]["value"] == 11
        assert by_key["RETENTION_DAYS"]["value"] == 5

        r = await c.post("/api/import/settings", json={
            "settings": {"MAX_ATTEMPTS": 0, "RETENTION_DAYS": 6}})
        assert r.status_code == 400
        by_key = {s["key"]: s for s in (await c.get("/api/settings")).json()["settings"]}
        assert by_key["MAX_ATTEMPTS"]["value"] == 4
        assert by_key["RETENTION_DAYS"]["value"] == 5

    _run_test(_go)


def test_settings_defaults_seeded_in_db_and_static_lists_empty():
    async def _go(c):
        from app import config, settings

        # Operational defaults are not defined in source files anymore.
        for attr in ("MAX_ATTEMPTS", "RESPONSE_FILTER_TERMS",
                     "RESPONSE_FILTER_REGEXES", "SMART_PULL_MODERN_TAGS",
                     "OLLAMA_TLS_VERIFY", "RETENTION_DAYS"):
            assert not hasattr(config, attr), attr

        db = app.main.app.state.db
        cur = await db.execute(
            "SELECT key, value_json FROM app_settings_defaults")
        rows = {r["key"]: json.loads(r["value_json"]) for r in await cur.fetchall()}
        assert set(rows) == {spec["key"] for spec in settings.SETTINGS}
        assert rows["RESPONSE_FILTER_TERMS"] == []
        assert rows["RESPONSE_FILTER_REGEXES"] == []
        assert rows["SMART_PULL_MODERN_TAGS"] == []
        assert rows["MAX_ATTEMPTS"] == 5

        data = (await c.get("/api/settings")).json()
        by_key = {s["key"]: s for s in data["settings"]}
        for key in ("RESPONSE_FILTER_TERMS", "RESPONSE_FILTER_REGEXES",
                    "SMART_PULL_MODERN_TAGS"):
            assert by_key[key]["value"] == []
            assert by_key[key]["default"] == []
            assert by_key[key]["source"] == "default"

        # The defaults table is the runtime source of truth: editing it and
        # reloading changes the effective value and the exposed default.
        await db.execute(
            "UPDATE app_settings_defaults SET value_json = ? WHERE key = ?",
            (json.dumps(9), "MAX_ATTEMPTS"))
        await settings.load_from_db(db)
        data = (await c.get("/api/settings")).json()
        by_key = {s["key"]: s for s in data["settings"]}
        assert by_key["MAX_ATTEMPTS"]["value"] == 9
        assert by_key["MAX_ATTEMPTS"]["default"] == 9
        assert by_key["MAX_ATTEMPTS"]["source"] == "default"

    _run_test(_go)


def test_settings_env_precedence_and_parsing(monkeypatch):
    monkeypatch.setenv("DEFAULT_NUM_PREDICT", "4096")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("RESPONSE_FILTER_TERMS", "alpha, beta")

    async def _go(c):
        data = (await c.get("/api/settings")).json()
        by_key = {s["key"]: s for s in data["settings"]}
        assert by_key["DEFAULT_NUM_PREDICT"]["value"] == 4096
        assert by_key["DEFAULT_NUM_PREDICT"]["default"] == 32768
        assert by_key["DEFAULT_NUM_PREDICT"]["source"] == "env"
        assert by_key["LOG_LEVEL"]["value"] == "DEBUG"
        assert by_key["LOG_LEVEL"]["source"] == "env"
        assert by_key["RESPONSE_FILTER_TERMS"]["value"] == ["alpha", "beta"]
        assert by_key["RESPONSE_FILTER_TERMS"]["source"] == "env"

        # DB override wins over env; reset reveals env again.
        r = await c.patch("/api/settings", json={
            "DEFAULT_NUM_PREDICT": 2048,
            "RESPONSE_FILTER_TERMS": ["db-term"],
        })
        assert r.status_code == 200, r.text
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["DEFAULT_NUM_PREDICT"]["value"] == 2048
        assert by_key["DEFAULT_NUM_PREDICT"]["source"] == "db"
        assert by_key["RESPONSE_FILTER_TERMS"]["value"] == ["db-term"]

        r = await c.patch("/api/settings", json={
            "DEFAULT_NUM_PREDICT": None,
            "RESPONSE_FILTER_TERMS": None,
        })
        assert r.status_code == 200, r.text
        by_key = {s["key"]: s for s in r.json()["settings"]}
        assert by_key["DEFAULT_NUM_PREDICT"]["value"] == 4096
        assert by_key["DEFAULT_NUM_PREDICT"]["source"] == "env"
        assert by_key["RESPONSE_FILTER_TERMS"]["value"] == ["alpha", "beta"]
        assert by_key["RESPONSE_FILTER_TERMS"]["source"] == "env"

    _run_test(_go)


def test_settings_migration_v4_preserves_overrides_and_seeds_defaults():
    import sqlite3

    directory = tempfile.mkdtemp(prefix="guberlm-test-")
    db_path = os.path.join(directory, "guberlm.db")
    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE app_settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at REAL
        );
        CREATE TABLE app_settings_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            old_value_json TEXT,
            new_value_json TEXT,
            changed_at REAL NOT NULL
        );
        INSERT INTO app_settings (key, value_json, updated_at)
        VALUES ('MAX_ATTEMPTS', '8', 1.0);
        PRAGMA user_version = 4;
    """)
    con.commit()
    con.close()

    async def _go(c):
        from app import database, settings
        cur = await app.main.app.state.db.execute(
            "SELECT value_json FROM app_settings WHERE key = 'MAX_ATTEMPTS'")
        assert json.loads((await cur.fetchone())[0]) == 8
        cur = await app.main.app.state.db.execute(
            "SELECT COUNT(*) FROM app_settings_defaults")
        assert int((await cur.fetchone())[0]) == len(settings.SETTINGS)
        assert settings.get("MAX_ATTEMPTS") == 8
        assert settings.source("MAX_ATTEMPTS") == "db"
        assert settings.get("RETENTION_DAYS") == 7
        assert settings.source("RETENTION_DAYS") == "default"
        assert await database.get_schema_version(app.main.app.state.db) == database.SCHEMA_VERSION

    _run_test(_go, data_dir=directory)


def test_settings_migration_v6_rebalances_defaults_and_preserves_overrides():
    import sqlite3

    directory = tempfile.mkdtemp(prefix="guberlm-test-")
    db_path = os.path.join(directory, "guberlm.db")
    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE app_settings_defaults (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at REAL
        );
        INSERT INTO app_settings_defaults (key, value_json, updated_at)
        VALUES ('ROUTER_W_SUCCESS', '0.55', 1.0),
               ('ROUTER_W_TTFT', '0.2', 1.0);
        PRAGMA user_version = 5;
    """)
    con.commit()
    con.close()

    async def _go(c):
        from app import database, settings
        assert settings.get("ROUTER_W_SUCCESS") == 0.3
        assert settings.get("ROUTER_W_TTFT") == 0.4
        assert settings.get("ROUTER_MIN_SAMPLES") == 2
        cur = await app.main.app.state.db.execute(
            "SELECT COUNT(*) FROM app_settings_defaults")
        assert int((await cur.fetchone())[0]) == len(settings.SETTINGS)
        assert await database.get_schema_version(app.main.app.state.db) == database.SCHEMA_VERSION

    _run_test(_go, data_dir=directory)
