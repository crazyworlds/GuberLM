import asyncio
import contextlib
import contextvars
import json
import os
import sqlite3
import time
import weakref
from urllib.parse import quote

import aiosqlite

from . import config, settings
from .url_utils import normalize_node_url

_UNSET = object()
_ACTIVE_TX = contextvars.ContextVar("guberlm_db_tx", default=None)
_WRITE_LOCKS = weakref.WeakKeyDictionary()


class _WriteLockEntry:
    __slots__ = ("loop", "lock")

    def __init__(self, loop):
        self.loop = loop
        self.lock = asyncio.Lock()


def _write_lock(db):
    """Per-connection asyncio lock, recreated if the event loop changes."""
    loop = asyncio.get_running_loop()
    entry = _WRITE_LOCKS.get(db)
    if entry is None or entry.loop is not loop:
        entry = _WriteLockEntry(loop)
        _WRITE_LOCKS[db] = entry
    return entry.lock


@contextlib.asynccontextmanager
async def write_transaction(db):
    """Serialize writers on the shared connection and commit once on exit.

    Nested calls in the same task join the outer transaction, so composite
    operations (request + attempts, node status + catalog + metrics, ...) emit
    a single SQLite commit instead of one per statement group.
    """
    task = asyncio.current_task()
    active = _ACTIVE_TX.get()
    # Only the task that actually owns the transaction may join it; a child
    # task inherits the contextvar value but must still respect the write lock.
    if active is not None and active[0] is db and active[1] is task:
        yield db
        return
    async with _write_lock(db):
        # Recover a connection left inside a transaction by a cancelled or
        # interrupted BEGIN/COMMIT; otherwise every later write would fail with
        # "cannot start a transaction within a transaction".
        if getattr(db, "in_transaction", False):
            try:
                await db.rollback()
            except Exception:
                pass
        # A cancelled task can leave a queued BEGIN ahead of ours (aiosqlite
        # does not cancel queued operations). In that case BEGIN fails with
        # "cannot start a transaction within a transaction": roll back the
        # stale transaction and retry once while still holding the lock.
        for attempt in range(2):
            try:
                await db.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if attempt == 0 and "within a transaction" in str(exc).lower():
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    continue
                raise
        token = _ACTIVE_TX.set((db, task))
        try:
            yield db
        except BaseException:
            try:
                await db.rollback()
            except Exception:
                pass
            raise
        else:
            try:
                await db.commit()
            except BaseException:
                try:
                    await db.rollback()
                except Exception:
                    pass
                raise
        finally:
            _ACTIVE_TX.reset(token)

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    description TEXT NOT NULL,
    applied_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    priority INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 1,
    insecure_skip_verify INTEGER NOT NULL DEFAULT 1,
    api_key TEXT,
    check_interval INTEGER NOT NULL DEFAULT 10,
    check_timeout INTEGER NOT NULL DEFAULT 5,
    created_at TEXT,
    updated_at TEXT,
    last_status TEXT,
    last_check REAL,
    last_error TEXT,
    latency_ms INTEGER
);
CREATE TABLE IF NOT EXISTS node_models (
    node_id INTEGER REFERENCES nodes(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    kind_override TEXT,
    size INTEGER,
    digest TEXT,
    modified_at TEXT,
    details_json TEXT,
    first_seen TEXT,
    last_seen TEXT,
    loaded INTEGER NOT NULL DEFAULT 0,
    vram_bytes INTEGER,
    PRIMARY KEY(node_id, model_name)
);
CREATE TABLE IF NOT EXISTS model_overrides (
    model_name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS routing_stats (
    node_id INTEGER REFERENCES nodes(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL,
    successes INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    cooldown_until REAL,
    last_error TEXT,
    last_error_at REAL,
    ttft_ewma_ms REAL,
    tokens_per_sec_ewma REAL,
    best_ttft_ms REAL,
    best_tokens_per_sec REAL,
    max_num_predict INTEGER,
    max_num_ctx INTEGER,
    limit_error_at REAL,
    updated_at REAL,
    PRIMARY KEY(node_id, model_name)
);
CREATE TABLE IF NOT EXISTS node_metrics (
    node_id INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
    max_vram_bytes INTEGER,
    max_vram_model TEXT,
    max_model_size_bytes INTEGER,
    max_model_size_model TEXT,
    max_loaded_vram_bytes INTEGER,
    max_loaded_ram_bytes INTEGER,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    ts REAL,
    endpoint TEXT,
    model TEXT,
    node_id INTEGER,
    status TEXT,
    status_code INTEGER,
    ok INTEGER,
    attempts INTEGER,
    retries INTEGER,
    latency_ms INTEGER,
    ttft_ms INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    error TEXT,
    stream INTEGER
);
CREATE TABLE IF NOT EXISTS request_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT REFERENCES requests(id) ON DELETE CASCADE,
    attempt INTEGER,
    node_id INTEGER,
    model_name TEXT,
    status_code INTEGER,
    ok INTEGER,
    error TEXT,
    latency_ms INTEGER,
    ttft_ms INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    ts REAL
);
CREATE TABLE IF NOT EXISTS node_status_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id INTEGER REFERENCES nodes(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    status TEXT NOT NULL,
    latency_ms INTEGER,
    error TEXT,
    transition INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS response_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    request_id TEXT,
    endpoint TEXT,
    model TEXT,
    node_id INTEGER,
    node_name TEXT,
    stream INTEGER NOT NULL DEFAULT 0,
    markers_json TEXT,
    snippet TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);
CREATE INDEX IF NOT EXISTS idx_requests_model ON requests(model);
CREATE INDEX IF NOT EXISTS idx_request_attempts_req ON request_attempts(request_id);
CREATE INDEX IF NOT EXISTS idx_request_attempts_ts ON request_attempts(ts);
CREATE INDEX IF NOT EXISTS idx_routing_stats_model ON routing_stats(model_name);
CREATE INDEX IF NOT EXISTS idx_node_models_model ON node_models(model_name);
CREATE INDEX IF NOT EXISTS idx_status_events_ts ON node_status_events(ts);
CREATE INDEX IF NOT EXISTS idx_status_events_node_ts ON node_status_events(node_id, ts);
CREATE INDEX IF NOT EXISTS idx_response_alerts_ts ON response_alerts(ts);
CREATE TABLE IF NOT EXISTS node_quarantine (
    node_id INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
    until REAL NOT NULL,
    reason TEXT,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS app_settings_defaults (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS app_settings_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL,
    old_value_json TEXT,
    new_value_json TEXT,
    changed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_settings_history_ts
    ON app_settings_history(changed_at);
"""

async def _ensure_columns(db, table, columns):
    cur = await db.execute(f"PRAGMA table_info({table})")
    existing = {r[1] for r in await cur.fetchall()}
    for name, ddl in columns:
        if name not in existing:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


# Current SQLite schema version stored in PRAGMA user_version and mirrored in
# schema_migrations. Bump this and append a migration when the schema changes.
SCHEMA_VERSION = 6


async def _migration_v1_initial(db):
    """Baseline schema (tables are created by executescript(SCHEMA))."""
    return


async def _migration_v2_columns_and_attempt_index(db):
    """Legacy record columns, node api_key and request_attempts.ts index."""
    await _ensure_columns(db, "routing_stats", [
        ("best_ttft_ms", "REAL"),
        ("best_tokens_per_sec", "REAL"),
    ])
    await _ensure_columns(db, "node_models", [
        ("digest", "TEXT"),
        ("modified_at", "TEXT"),
    ])
    await _ensure_columns(db, "nodes", [
        ("api_key", "TEXT"),
    ])
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_request_attempts_ts ON request_attempts(ts)")
    await db.execute(
        "UPDATE routing_stats SET best_ttft_ms = ttft_ewma_ms "
        "WHERE best_ttft_ms IS NULL AND ttft_ewma_ms IS NOT NULL")
    await db.execute(
        "UPDATE routing_stats SET best_tokens_per_sec = tokens_per_sec_ewma "
        "WHERE best_tokens_per_sec IS NULL AND tokens_per_sec_ewma IS NOT NULL")


async def _migration_v3_app_settings(db):
    """Runtime settings table (key/value JSON overrides)."""
    await db.execute(
        """CREATE TABLE IF NOT EXISTS app_settings (
               key TEXT PRIMARY KEY,
               value_json TEXT NOT NULL,
               updated_at REAL
           )""")


async def _migration_v4_settings_history(db):
    """Audit history table for runtime settings changes."""
    await db.execute(
        """CREATE TABLE IF NOT EXISTS app_settings_history (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               key TEXT NOT NULL,
               old_value_json TEXT,
               new_value_json TEXT,
               changed_at REAL NOT NULL
           )""")
    await db.execute(
        """CREATE INDEX IF NOT EXISTS idx_app_settings_history_ts
               ON app_settings_history(changed_at)""")


# Initial schema seed: these defaults live in app_settings_defaults after the
# v5 migration. Keep "static"/custom lists empty: operators populate them in
# the DB (or via env).
_INITIAL_SETTINGS_DEFAULTS = {
    "USER_AGENT": "ollama/0.40.21",
    "DEFAULT_PRIORITY": 100,
    "CHECK_INTERVAL_DEFAULT": 10,
    "CHECK_TIMEOUT_DEFAULT": 5,
    "CHECK_INTERVAL_MIN": 5,
    "CHECK_INTERVAL_MAX": 300,
    "NODE_VALIDATE_TIMEOUT": 8.0,
    "IMPORT_VALIDATE_TIMEOUT": 5.0,
    "MODEL_CLASSIFY_CACHE_TTL": 3600,
    "MAX_YAML_IMPORT_BYTES": 1024 * 1024,
    "UPSTREAM_CONNECT_TIMEOUT": 5.0,
    "UPSTREAM_READ_TIMEOUT": 600.0,
    "UPSTREAM_WRITE_TIMEOUT": 30.0,
    "UPSTREAM_POOL_TIMEOUT": 30.0,
    "OLLAMA_TLS_VERIFY": False,
    "HTTPX_MAX_CONNECTIONS": 100,
    "HTTPX_MAX_KEEPALIVE_CONNECTIONS": 20,
    "HTTPX_KEEPALIVE_EXPIRY": 30.0,
    "MAX_ATTEMPTS": 5,
    "PREFER_LOADED_ACROSS_PRIORITIES": False,
    "ALLOW_FREE_NODE_DOWNGRADE_ON_SATURATION": True,
    "STRIP_THINK_BLOCKS": False,
    "STICKY_SESSIONS_ENABLED": False,
    "STICKY_SESSION_TTL_SECONDS": 1800,
    "ROUTER_NEUTRAL_SUCCESS": 0.5,
    "ROUTER_SUCCESS_PRIOR": 2.0,
    "ROUTER_W_SUCCESS": 0.3,
    "ROUTER_W_TPS": 0.3,
    "ROUTER_W_TTFT": 0.4,
    "ROUTER_W_PRIORITY": 0.1,
    "ROUTER_TTFT_GOOD_MS": 1000,
    "ROUTER_TTFT_MAX_MS": 120000,
    "ROUTER_TPS_TARGET": 10.0,
    "ROUTER_UNKNOWN_SPEED": 0.3,
    "ROUTER_MIN_SAMPLES": 2,
    "ROUTER_STATS_TTL_SECONDS": 1800,
    "ROUTER_LOADED_BONUS": 0.15,
    "ROUTER_INFLIGHT_PENALTY": 0.25,
    "COOLDOWN_OOM_SECONDS": 300,
    "COOLDOWN_NETWORK_SECONDS": 20,
    "COOLDOWN_NODE_NETWORK_SECONDS": 10,
    "COOLDOWN_ERROR_SECONDS": 15,
    "COOLDOWN_RATE_LIMIT_SECONDS": 30,
    "COOLDOWN_METHOD_NOT_ALLOWED_SECONDS": 60,
    "DEFAULT_NUM_PREDICT": 32768,
    "DEFAULT_NUM_CTX": 32768,
    "NUM_CTX_SCALE_THRESHOLD_1": 25000,
    "NUM_CTX_SCALE_VALUE_1": 65536,
    "NUM_CTX_SCALE_THRESHOLD_2": 60000,
    "NUM_CTX_SCALE_VALUE_2": 131072,
    "FALLBACK_MIN_NUM_PREDICT": 128,
    "FALLBACK_MIN_NUM_CTX": 2048,
    "RESPONSE_FILTER_ENABLED": True,
    "RESPONSE_FILTER_BLOCK": True,
    "RESPONSE_FILTER_QUARANTINE_SECONDS": 21600,
    "RESPONSE_FILTER_STREAM_PREFIX_CHARS": 512,
    "RESPONSE_FILTER_TERMS": [],
    "RESPONSE_FILTER_REGEXES": [],
    "RESPONSE_FILTER_MAX_CHARS": 200000,
    "SMART_MIN_OLLAMA_VERSION": "0.40.0",
    "SMART_PULL_SMALL_PROFILE_GB": 8.0,
    "SMART_PULL_LARGE_PARAM_B": 27.0,
    "SMART_PULL_OOM_PARAM_RATIO": 0.8,
    "SMART_PULL_MODERN_TAGS": [],
    "RETENTION_DAYS": 7,
    "REQUEST_CAP": 200000,
    "ATTEMPT_CAP": 1000000,
    "STATUS_EVENT_CAP": 500000,
    "LIVE_WINDOW_SECONDS": 30,
    "LIVE_WINDOW_MAX_SECONDS": 3600,
    "HISTORY_DEFAULT_HOURS": 24,
    "HISTORY_MAX_HOURS": 168,
    "METRICS_WINDOW_SECONDS": 300,
    "WORKER_CHECK_CONCURRENCY": 8,
    "WORKER_HEALTH_LOOP_SECONDS": 5.0,
    "WORKER_CATALOG_INTERVAL_SECONDS": 60.0,
    "WORKER_RETENTION_INTERVAL_SECONDS": 600.0,
    "PULL_CONCURRENCY": 4,
    "IMPORT_CONCURRENCY": 8,
    "ZERO_SUCCESS_FAILURE_THRESHOLD": 3,
    "SQLITE_SYNCHRONOUS": "NORMAL",
    "SQLITE_BUSY_TIMEOUT_MS": 5000,
    "SQLITE_CACHE_SIZE_KB": 20000,
    "SQLITE_WAL_AUTOCHECKPOINT": 1000,
    "SQLITE_READ_POOL_SIZE": 2,
    "SQLITE_READ_CACHE_SIZE_KB": 8000,
    "GUBERLM_API_KEY": "",
    "LOG_LEVEL": "INFO",
    "EWMA_ALPHA": 0.3,
    "FALLBACK_LIMIT_REDUCTION_RATIO": 0.5,
    "TOKEN_CHARS_PER_TOKEN": 4.0,
    "IMAGE_TOKEN_ESTIMATE": 1024,
    "API_REQUESTS_MAX_LIMIT": 1000,
    "API_ALERTS_MAX_LIMIT": 1000,
}


async def _migration_v5_settings_defaults(db):
    """Initial settings schema: seed all defaults into the database."""
    await db.execute(
        """CREATE TABLE IF NOT EXISTS app_settings_defaults (
               key TEXT PRIMARY KEY,
               value_json TEXT NOT NULL,
               updated_at REAL
           )""")
    now = time.time()
    for key, value in _INITIAL_SETTINGS_DEFAULTS.items():
        await db.execute(
            """INSERT OR IGNORE INTO app_settings_defaults
               (key, value_json, updated_at) VALUES (?, ?, ?)""",
            (key, json.dumps(value, ensure_ascii=False), now))


async def _migration_v6_latency_ranking(db):
    """Seed latency-first routing defaults and rebalance legacy weights."""
    now = time.time()
    rebalanced = {
        "ROUTER_NEUTRAL_SUCCESS": (0.9, 0.5),
        "ROUTER_W_SUCCESS": (0.55, 0.3),
        "ROUTER_W_TPS": (0.25, 0.3),
        "ROUTER_W_TTFT": (0.2, 0.4),
    }
    for key, (old, new) in rebalanced.items():
        await db.execute(
            """UPDATE app_settings_defaults SET value_json = ?, updated_at = ?
               WHERE key = ? AND value_json = ?""",
            (json.dumps(new), now, key, json.dumps(old)))
    for key, value in _INITIAL_SETTINGS_DEFAULTS.items():
        await db.execute(
            """INSERT OR IGNORE INTO app_settings_defaults
               (key, value_json, updated_at) VALUES (?, ?, ?)""",
            (key, json.dumps(value, ensure_ascii=False), now))


MIGRATIONS = (
    (1, "initial schema", _migration_v1_initial),
    (2, "record columns, node api_key and request_attempts.ts index",
     _migration_v2_columns_and_attempt_index),
    (3, "app_settings table for runtime configuration", _migration_v3_app_settings),
    (4, "settings audit history table", _migration_v4_settings_history),
    (5, "initial settings defaults schema", _migration_v5_settings_defaults),
    (6, "latency-first node/model routing defaults",
     _migration_v6_latency_ranking),
)


async def get_schema_version(db):
    """Return the schema version recorded in the database (0 = unversioned)."""
    cur = await db.execute("PRAGMA user_version")
    row = await cur.fetchone()
    return int(row[0]) if row is not None else 0


async def _run_migrations(db):
    current = await get_schema_version(db)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema version {current} is newer than supported "
            f"version {SCHEMA_VERSION}")
    if current == SCHEMA_VERSION:
        return
    async with write_transaction(db):
        current = await get_schema_version(db)
        for version, description, migrate in MIGRATIONS:
            if version <= current:
                continue
            await migrate(db)
            await db.execute(
                """INSERT OR REPLACE INTO schema_migrations
                   (version, description, applied_at) VALUES (?, ?, ?)""",
                (version, description, time.time()))
            # SQLite does not bind PRAGMA values; version is a validated int.
            await db.execute(f"PRAGMA user_version = {int(version)}")


async def apply_runtime_pragmas(db):
    """(Re)apply writer connection PRAGMAs from the current settings snapshot."""
    sync_mode = str(settings.get("SQLITE_SYNCHRONOUS")).upper()
    await db.execute(f"PRAGMA synchronous={sync_mode}")
    busy_ms = max(0, int(settings.get("SQLITE_BUSY_TIMEOUT_MS")))
    await db.execute(f"PRAGMA busy_timeout={busy_ms}")
    cache_kb = max(0, int(settings.get("SQLITE_CACHE_SIZE_KB")))
    if cache_kb:
        await db.execute(f"PRAGMA cache_size=-{cache_kb}")
    checkpoint = max(0, int(settings.get("SQLITE_WAL_AUTOCHECKPOINT")))
    await db.execute(f"PRAGMA wal_autocheckpoint={checkpoint}")


async def init_db(path=None):
    path = path or config.DB_PATH
    if path != ":memory:" and os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    # isolation_level=None: explicit transactions are controlled by
    # write_transaction() so grouped writes share a single COMMIT.
    db = await aiosqlite.connect(path, isolation_level=None)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA foreign_keys=ON")
    await db.execute("PRAGMA temp_store=MEMORY")
    current = await get_schema_version(db)
    if current > SCHEMA_VERSION:
        await db.close()
        raise RuntimeError(
            f"database schema version {current} is newer than supported "
            f"version {SCHEMA_VERSION}")
    await db.executescript(SCHEMA)
    await _run_migrations(db)
    # The schema/defaults are now present: load the snapshot and apply PRAGMAs.
    await settings.load_from_db(db)
    await apply_runtime_pragmas(db)
    return db


async def init_read_db(path=None):
    """Open a separate read-only connection (WAL reader, never blocks writes)."""
    path = path or config.DB_PATH
    if path == ":memory:":
        db = await aiosqlite.connect(path, isolation_level=None)
    else:
        uri = "file:" + quote(os.path.abspath(path), safe="/") + "?mode=ro"
        try:
            db = await aiosqlite.connect(uri, uri=True, isolation_level=None)
        except sqlite3.OperationalError:
            # Fallback for unusual paths; query_only still forbids writes.
            db = await aiosqlite.connect(path, isolation_level=None)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA query_only=ON")
    await db.execute(
        f"PRAGMA busy_timeout={max(0, int(settings.get('SQLITE_BUSY_TIMEOUT_MS')))}")
    read_cache_kb = max(0, int(settings.get("SQLITE_READ_CACHE_SIZE_KB")))
    if read_cache_kb:
        await db.execute(f"PRAGMA cache_size=-{read_cache_kb}")
    await db.execute("PRAGMA temp_store=MEMORY")
    return db


async def init_read_pool(path=None, size=None):
    """Open the configured number of dedicated read-only connections."""
    path = path or config.DB_PATH
    if path == ":memory:":
        return []
    if size is None:
        size = settings.get("SQLITE_READ_POOL_SIZE")
    size = max(1, min(int(size), 8))
    dbs = []
    try:
        for _ in range(size):
            dbs.append(await init_read_db(path))
    except Exception:
        for db in dbs:
            try:
                await db.close()
            except Exception:
                pass
        raise
    return dbs


async def close_read_pool(dbs):
    for db in dbs or []:
        try:
            await db.close()
        except Exception:
            pass


async def execute_fetchone(db, *args, **kwargs):
    cur = await db.execute(*args, **kwargs)
    return await cur.fetchone()

async def cleanup_retention(db):
    retention_days = settings.get("RETENTION_DAYS")
    cutoff = time.time() - retention_days * 86400
    async with write_transaction(db):
        await db.execute("DELETE FROM request_attempts WHERE request_id IN (SELECT id FROM requests WHERE ts < ?)", (cutoff,))
        await db.execute("DELETE FROM requests WHERE ts < ?", (cutoff,))
        # enforce caps: keep the most recent rows
        await db.execute(
            "DELETE FROM requests WHERE id IN ("
            "SELECT id FROM requests ORDER BY ts DESC LIMIT -1 OFFSET ?)",
            (settings.get("REQUEST_CAP"),))
        await db.execute(
            "DELETE FROM request_attempts WHERE id IN ("
            "SELECT id FROM request_attempts ORDER BY ts DESC LIMIT -1 OFFSET ?)",
            (settings.get("ATTEMPT_CAP"),))
        await db.execute("DELETE FROM node_status_events WHERE ts < ?", (cutoff,))
        await db.execute("DELETE FROM response_alerts WHERE ts < ?", (cutoff,))
        await db.execute(
            "DELETE FROM node_status_events WHERE id IN ("
            "SELECT id FROM node_status_events ORDER BY ts DESC LIMIT -1 OFFSET ?)",
            (settings.get("STATUS_EVENT_CAP"),))

# ---------- node CRUD ----------

async def get_nodes(db):
    cur = await db.execute("SELECT * FROM nodes ORDER BY priority DESC, id ASC")
    return [dict(r) for r in await cur.fetchall()]

async def get_node(db, node_id):
    cur = await db.execute("SELECT * FROM nodes WHERE id = ?", (node_id,))
    row = await cur.fetchone()
    return dict(row) if row else None

async def get_node_by_url(db, url):
    try:
        url = normalize_node_url(url)
    except ValueError:
        url = str(url).rstrip("/")
    cur = await db.execute("SELECT * FROM nodes WHERE url = ?", (url,))
    row = await cur.fetchone()
    return dict(row) if row else None

async def create_node(db, node):
    now = time.time()
    url = normalize_node_url(node["url"])
    api_key = node.get("api_key")
    api_key = str(api_key).strip() if api_key is not None else None
    api_key = api_key or None
    async with write_transaction(db):
        cur = await db.execute(
            """INSERT INTO nodes (name, url, priority, enabled, insecure_skip_verify, api_key,
               check_interval, check_timeout, created_at, updated_at, last_status, last_check)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (node.get("name") or url, url, int(node.get("priority", settings.get("DEFAULT_PRIORITY"))),
             int(node.get("enabled", 1)), int(node.get("insecure_skip_verify", 1)), api_key,
             int(node.get("check_interval", settings.get("CHECK_INTERVAL_DEFAULT"))),
             int(node.get("check_timeout", settings.get("CHECK_TIMEOUT_DEFAULT"))),
             now, now, "unknown", None))
        return cur.lastrowid

async def update_node(db, node_id, fields):
    if not fields:
        return
    fields = dict(fields)
    if "url" in fields:
        fields["url"] = normalize_node_url(fields["url"])
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [node_id]
    async with write_transaction(db):
        await db.execute(f"UPDATE nodes SET {cols} WHERE id = ?", vals)

async def delete_node(db, node_id):
    async with write_transaction(db):
        await db.execute("DELETE FROM nodes WHERE id = ?", (node_id,))

# ---------- node_models catalog ----------

async def upsert_node_models(db, node_id, models):
    """Replace the catalog for a node with the discovered models."""
    now = time.time()
    rows = [
        (node_id, m.get("name"), m.get("kind", "chat"), m.get("kind_override"),
         m.get("size"), m.get("digest"), m.get("modified_at"), m.get("details_json"),
         now, now, m.get("vram_bytes"))
        for m in (models or [])
    ]
    async with write_transaction(db):
        await db.execute("DELETE FROM node_models WHERE node_id = ?", (node_id,))
        if rows:
            await db.executemany(
                """INSERT INTO node_models (node_id, model_name, kind, kind_override, size,
                   digest, modified_at, details_json, first_seen, last_seen, loaded, vram_bytes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                rows)

async def get_node_models(db, node_id=None):
    if node_id is not None:
        cur = await db.execute("SELECT * FROM node_models WHERE node_id = ? ORDER BY model_name", (node_id,))
    else:
        cur = await db.execute("SELECT * FROM node_models ORDER BY model_name, node_id")
    return [dict(r) for r in await cur.fetchall()]

async def set_model_loaded(db, node_id, model_name, loaded, vram_bytes=None):
    now = time.time()
    async with write_transaction(db):
        await db.execute(
            """INSERT INTO node_models (node_id, model_name, kind, kind_override, size,
               details_json, first_seen, last_seen, loaded, vram_bytes)
               VALUES (?, ?, 'chat', NULL, NULL, NULL, ?, ?, ?, ?)
               ON CONFLICT(node_id, model_name) DO UPDATE SET
               loaded=excluded.loaded, vram_bytes=excluded.vram_bytes, last_seen=excluded.last_seen""",
            (node_id, model_name, now, now, int(loaded), vram_bytes))

async def get_model_overrides(db):
    cur = await db.execute("SELECT model_name, kind FROM model_overrides")
    return {r["model_name"]: r["kind"] for r in await cur.fetchall()}

async def set_model_kind_override(db, model_name, kind):
    now = time.time()
    async with write_transaction(db):
        await db.execute(
            """INSERT INTO model_overrides (model_name, kind, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(model_name) DO UPDATE SET kind=excluded.kind, updated_at=excluded.updated_at""",
            (model_name, kind, now))

# ---------- routing stats ----------

async def get_routing_stats(db):
    cur = await db.execute("SELECT * FROM routing_stats")
    return [dict(r) for r in await cur.fetchall()]

async def _ensure_routing_row(db, node_id, model_name):
    await db.execute(
        "INSERT OR IGNORE INTO routing_stats (node_id, model_name, updated_at) VALUES (?, ?, ?)",
        (node_id, model_name, time.time()))

async def save_routing_limit(db, node_id, model_name, max_num_predict=None, max_num_ctx=None):
    now = time.time()
    async with write_transaction(db):
        await _ensure_routing_row(db, node_id, model_name)
        await db.execute(
            """UPDATE routing_stats SET
               max_num_predict = COALESCE(?, max_num_predict),
               max_num_ctx = COALESCE(?, max_num_ctx),
               limit_error_at = ?, updated_at = ?
               WHERE node_id = ? AND model_name = ?""",
            (max_num_predict, max_num_ctx, now, now, node_id, model_name))

async def save_routing_cooldown(db, node_id, model_name, until):
    now = time.time()
    async with write_transaction(db):
        await _ensure_routing_row(db, node_id, model_name)
        await db.execute(
            "UPDATE routing_stats SET cooldown_until = ?, updated_at = ? WHERE node_id = ? AND model_name = ?",
            (until, now, node_id, model_name))

async def save_routing_tps(db, node_id, model_name, tps):
    now = time.time()
    alpha = settings.get("EWMA_ALPHA")
    keep = 1.0 - alpha
    async with write_transaction(db):
        await _ensure_routing_row(db, node_id, model_name)
        await db.execute(
            """UPDATE routing_stats SET
               tokens_per_sec_ewma = CASE WHEN tokens_per_sec_ewma IS NULL THEN ?
                                          ELSE ?*tokens_per_sec_ewma + ?*? END,
               best_tokens_per_sec = CASE WHEN best_tokens_per_sec IS NULL OR ? > best_tokens_per_sec
                                          THEN ? ELSE best_tokens_per_sec END,
               updated_at = ? WHERE node_id = ? AND model_name = ?""",
            (tps, keep, alpha, tps, tps, tps, now, node_id, model_name))

async def record_routing_attempt(db, node_id, model_name, ok, ttft_ms=None, tps=None,
                                 error=None, *, cooldown_until=_UNSET,
                                 max_num_predict=_UNSET, max_num_ctx=_UNSET):
    """Record an attempt and optional cooldown/limit updates in one commit."""
    now = time.time()
    async with write_transaction(db):
        await _ensure_routing_row(db, node_id, model_name)
        if ok:
            alpha = settings.get("EWMA_ALPHA")
            keep = 1.0 - alpha
            await db.execute(
                """UPDATE routing_stats SET
                   successes = successes + 1,
                   last_error = NULL,
                   last_error_at = NULL,
                   ttft_ewma_ms = CASE WHEN ? IS NULL THEN ttft_ewma_ms
                                       WHEN ttft_ewma_ms IS NULL THEN ?
                                       ELSE ?*ttft_ewma_ms + ?*? END,
                   best_ttft_ms = CASE WHEN ? IS NULL THEN best_ttft_ms
                                       WHEN best_ttft_ms IS NULL OR ? < best_ttft_ms THEN ?
                                       ELSE best_ttft_ms END,
                   tokens_per_sec_ewma = CASE WHEN ? IS NULL THEN tokens_per_sec_ewma
                                       WHEN tokens_per_sec_ewma IS NULL THEN ?
                                       ELSE ?*tokens_per_sec_ewma + ?*? END,
                   best_tokens_per_sec = CASE WHEN ? IS NULL THEN best_tokens_per_sec
                                              WHEN best_tokens_per_sec IS NULL OR ? > best_tokens_per_sec
                                              THEN ? ELSE best_tokens_per_sec END,
                   updated_at = ?
                   WHERE node_id = ? AND model_name = ?""",
                (ttft_ms, ttft_ms, keep, alpha, ttft_ms,
                 ttft_ms, ttft_ms, ttft_ms,
                 tps, tps, keep, alpha, tps,
                 tps, tps, tps,
                 now, node_id, model_name))
        else:
            await db.execute(
                """UPDATE routing_stats SET
                   failures = failures + 1, last_error = ?, last_error_at = ?, updated_at = ?
                   WHERE node_id = ? AND model_name = ?""",
                ((error or "")[:2000], now, now, node_id, model_name))
        if cooldown_until is not _UNSET:
            await db.execute(
                "UPDATE routing_stats SET cooldown_until = ?, updated_at = ? "
                "WHERE node_id = ? AND model_name = ?",
                (cooldown_until, now, node_id, model_name))
        if max_num_predict is not _UNSET or max_num_ctx is not _UNSET:
            pred = None if max_num_predict is _UNSET else max_num_predict
            ctx = None if max_num_ctx is _UNSET else max_num_ctx
            await db.execute(
                """UPDATE routing_stats SET
                   max_num_predict = COALESCE(?, max_num_predict),
                   max_num_ctx = COALESCE(?, max_num_ctx),
                   limit_error_at = ?, updated_at = ?
                   WHERE node_id = ? AND model_name = ?""",
                (pred, ctx, now, now, node_id, model_name))

# ---------- node memory/performance records ----------

async def get_node_metrics(db, node_id=None):
    if node_id is not None:
        cur = await db.execute("SELECT * FROM node_metrics WHERE node_id = ?", (node_id,))
        row = await cur.fetchone()
        return dict(row) if row else None
    cur = await db.execute("SELECT * FROM node_metrics")
    return [dict(r) for r in await cur.fetchall()]


async def record_node_metrics(db, node_id, *, max_vram_bytes=None, max_vram_model=None,
                              max_model_size_bytes=None, max_model_size_model=None,
                              max_loaded_vram_bytes=None, max_loaded_ram_bytes=None):
    """Keep the best-ever observed memory figures per node (monotonic max)."""
    now = time.time()
    async with write_transaction(db):
        await db.execute(
            """INSERT INTO node_metrics (node_id, max_vram_bytes, max_vram_model,
                   max_model_size_bytes, max_model_size_model, max_loaded_vram_bytes,
                   max_loaded_ram_bytes, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(node_id) DO UPDATE SET
                 max_vram_model = CASE
                   WHEN excluded.max_vram_bytes IS NOT NULL
                    AND (node_metrics.max_vram_bytes IS NULL
                         OR excluded.max_vram_bytes > node_metrics.max_vram_bytes)
                   THEN excluded.max_vram_model ELSE node_metrics.max_vram_model END,
                 max_vram_bytes = CASE
                   WHEN excluded.max_vram_bytes IS NULL THEN node_metrics.max_vram_bytes
                   WHEN node_metrics.max_vram_bytes IS NULL
                     OR excluded.max_vram_bytes > node_metrics.max_vram_bytes
                   THEN excluded.max_vram_bytes ELSE node_metrics.max_vram_bytes END,
                 max_model_size_model = CASE
                   WHEN excluded.max_model_size_bytes IS NOT NULL
                    AND (node_metrics.max_model_size_bytes IS NULL
                         OR excluded.max_model_size_bytes > node_metrics.max_model_size_bytes)
                   THEN excluded.max_model_size_model ELSE node_metrics.max_model_size_model END,
                 max_model_size_bytes = CASE
                   WHEN excluded.max_model_size_bytes IS NULL THEN node_metrics.max_model_size_bytes
                   WHEN node_metrics.max_model_size_bytes IS NULL
                     OR excluded.max_model_size_bytes > node_metrics.max_model_size_bytes
                   THEN excluded.max_model_size_bytes ELSE node_metrics.max_model_size_bytes END,
                 max_loaded_vram_bytes = CASE
                   WHEN excluded.max_loaded_vram_bytes IS NULL THEN node_metrics.max_loaded_vram_bytes
                   WHEN node_metrics.max_loaded_vram_bytes IS NULL
                     OR excluded.max_loaded_vram_bytes > node_metrics.max_loaded_vram_bytes
                   THEN excluded.max_loaded_vram_bytes ELSE node_metrics.max_loaded_vram_bytes END,
                 max_loaded_ram_bytes = CASE
                   WHEN excluded.max_loaded_ram_bytes IS NULL THEN node_metrics.max_loaded_ram_bytes
                   WHEN node_metrics.max_loaded_ram_bytes IS NULL
                     OR excluded.max_loaded_ram_bytes > node_metrics.max_loaded_ram_bytes
                   THEN excluded.max_loaded_ram_bytes ELSE node_metrics.max_loaded_ram_bytes END,
                 updated_at = excluded.updated_at""",
            (node_id, max_vram_bytes, max_vram_model, max_model_size_bytes, max_model_size_model,
             max_loaded_vram_bytes, max_loaded_ram_bytes, now))


# ---------- request logging ----------

async def log_request(db, req):
    async with write_transaction(db):
        await _insert_request(db, req)

async def log_attempt(db, request_id, attempt):
    async with write_transaction(db):
        await _insert_attempt(db, request_id, attempt)

async def _insert_request(db, req):
    await db.execute(
        """INSERT INTO requests (id, ts, endpoint, model, node_id, status, status_code, ok,
           attempts, retries, latency_ms, ttft_ms, prompt_tokens, completion_tokens, error, stream)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (req["id"], req["ts"], req["endpoint"], req.get("model"), req.get("node_id"),
         req.get("status"), req.get("status_code"), int(req.get("ok", 0)),
         req.get("attempts", 1), req.get("retries", 0), req.get("latency_ms"),
         req.get("ttft_ms"), req.get("prompt_tokens"), req.get("completion_tokens"),
         req.get("error"), int(req.get("stream", 0))))

async def _insert_attempt(db, request_id, attempt):
    await db.execute(
        """INSERT INTO request_attempts (request_id, attempt, node_id, model_name, status_code,
           ok, error, latency_ms, ttft_ms, prompt_tokens, completion_tokens, ts)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (request_id, attempt.get("attempt"), attempt.get("node_id"), attempt.get("model_name"),
         attempt.get("status_code"), int(attempt.get("ok", 0)), attempt.get("error"),
         attempt.get("latency_ms"), attempt.get("ttft_ms"), attempt.get("prompt_tokens"),
         attempt.get("completion_tokens"), attempt.get("ts", time.time())))

async def log_request_and_attempts(db, req, attempts_log=None):
    """Persist a request row and all its attempt rows in one transaction."""
    attempts_log = attempts_log or []
    async with write_transaction(db):
        await _insert_request(db, req)
        if attempts_log:
            await db.executemany(
                """INSERT INTO request_attempts (request_id, attempt, node_id, model_name,
                   status_code, ok, error, latency_ms, ttft_ms, prompt_tokens,
                   completion_tokens, ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (req["id"], a.get("attempt"), a.get("node_id"), a.get("model_name"),
                     a.get("status_code"), int(a.get("ok", 0)), a.get("error"),
                     a.get("latency_ms"), a.get("ttft_ms"), a.get("prompt_tokens"),
                     a.get("completion_tokens"), a.get("ts", time.time()))
                    for a in attempts_log
                ])

async def get_requests(db, limit=100, model=None, node_id=None, status=None):
    where = []
    params = []
    if model:
        where.append("model = ?"); params.append(model)
    if node_id is not None:
        where.append("node_id = ?"); params.append(node_id)
    if status:
        where.append("status = ?"); params.append(status)
    sql = "SELECT * FROM requests"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts DESC LIMIT ?"
    params.append(limit)
    cur = await db.execute(sql, params)
    return [dict(r) for r in await cur.fetchall()]

async def get_attempts(db, request_id):
    cur = await db.execute("SELECT * FROM request_attempts WHERE request_id = ? ORDER BY attempt", (request_id,))
    return [dict(r) for r in await cur.fetchall()]


async def get_attempts_for_requests(db, request_ids):
    """Fetch attempts for many requests in one query per chunk (avoids N+1)."""
    ids = [rid for rid in (request_ids or []) if rid]
    if not ids:
        return {}
    grouped = {rid: [] for rid in ids}
    unique_ids = list(dict.fromkeys(ids))
    chunk_size = 500  # stay below SQLite's bind-variable limit
    for start in range(0, len(unique_ids), chunk_size):
        chunk = unique_ids[start:start + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        cur = await db.execute(
            f"SELECT * FROM request_attempts WHERE request_id IN ({placeholders}) "
            "ORDER BY request_id, attempt",
            chunk)
        for row in await cur.fetchall():
            item = dict(row)
            grouped.setdefault(item.get("request_id"), []).append(item)
    return grouped

# ---------- node status history ----------

async def record_node_status(db, node_id, online, latency_ms=None, error=None,
                             transition=False, ts=None):
    async with write_transaction(db):
        await db.execute(
            """INSERT INTO node_status_events
               (node_id, ts, status, latency_ms, error, transition)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (int(node_id), ts if ts is not None else time.time(),
             "online" if online else "offline",
             int(latency_ms) if latency_ms is not None else None,
             (str(error)[:500] if error else None),
             1 if transition else 0))

async def get_node_status_summary(db, since):
    cur = await db.execute(
        """SELECT node_id,
                  COUNT(*) AS checks,
                  COALESCE(SUM(CASE WHEN status = 'online' THEN 1 ELSE 0 END), 0) AS online_checks,
                  COALESCE(SUM(CASE WHEN status = 'offline' THEN 1 ELSE 0 END), 0) AS offline_checks,
                  AVG(CASE WHEN status = 'online' AND latency_ms IS NOT NULL THEN latency_ms END) AS avg_latency_ms,
                  MAX(CASE WHEN status = 'online' THEN latency_ms END) AS max_latency_ms,
                  COALESCE(SUM(CASE WHEN transition = 1 THEN 1 ELSE 0 END), 0) AS transitions,
                  COALESCE(SUM(CASE WHEN transition = 1 AND status = 'offline' THEN 1 ELSE 0 END), 0) AS offline_events,
                  MAX(ts) AS last_event_ts
           FROM node_status_events
           WHERE ts >= ?
           GROUP BY node_id""", (since,))
    return [dict(r) for r in await cur.fetchall()]

async def get_status_transitions(db, since, limit=100):
    cur = await db.execute(
        """SELECT node_id, ts, status, latency_ms, error
           FROM node_status_events
           WHERE ts >= ? AND transition = 1
           ORDER BY ts DESC LIMIT ?""", (since, int(limit)))
    return [dict(r) for r in await cur.fetchall()]


# ---------- usage aggregates (live + historical) ----------

_GEN_TOKENS_SQL = (
    "SUM(CASE WHEN ok = 1 AND completion_tokens IS NOT NULL AND latency_ms IS NOT NULL "
    "AND latency_ms > COALESCE(ttft_ms, 0) THEN completion_tokens ELSE 0 END)"
)
_GEN_MS_SQL = (
    "SUM(CASE WHEN ok = 1 AND completion_tokens IS NOT NULL AND latency_ms IS NOT NULL "
    "AND latency_ms > COALESCE(ttft_ms, 0) THEN (latency_ms - COALESCE(ttft_ms, 0)) ELSE 0 END)"
)
_USAGE_COLS = f"""
    COUNT(*) AS requests,
    COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok,
    COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS fail,
    COALESCE(SUM(CASE WHEN attempts > 1 THEN 1 ELSE 0 END), 0) AS failovers,
    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
    AVG(CASE WHEN latency_ms IS NOT NULL THEN latency_ms END) AS avg_latency_ms,
    AVG(CASE WHEN ttft_ms IS NOT NULL THEN ttft_ms END) AS avg_ttft_ms,
    COALESCE({_GEN_TOKENS_SQL}, 0) AS gen_tokens,
    COALESCE({_GEN_MS_SQL}, 0) AS gen_ms
"""

async def get_requests_since(db, since, limit=100):
    cur = await db.execute(
        "SELECT * FROM requests WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
        (since, int(limit)))
    return [dict(r) for r in await cur.fetchall()]

async def get_usage_summary(db, since):
    cur = await db.execute(f"SELECT {_USAGE_COLS} FROM requests WHERE ts >= ?", (since,))
    row = await cur.fetchone()
    return dict(row) if row else {}

async def get_usage_by_node(db, since):
    cur = await db.execute(
        f"SELECT node_id, {_USAGE_COLS} FROM requests WHERE ts >= ? GROUP BY node_id",
        (since,))
    return [dict(r) for r in await cur.fetchall()]

async def get_usage_by_model(db, since):
    cur = await db.execute(
        f"""SELECT model, {_USAGE_COLS},
                   COUNT(DISTINCT node_id) AS nodes_count
            FROM requests
            WHERE ts >= ? AND model IS NOT NULL
            GROUP BY model""", (since,))
    return [dict(r) for r in await cur.fetchall()]

async def get_failed_attempts_by_node(db, since):
    cur = await db.execute(
        """SELECT node_id, COUNT(*) AS failed_attempts
           FROM request_attempts
           WHERE ts >= ? AND ok = 0
           GROUP BY node_id""", (since,))
    return [dict(r) for r in await cur.fetchall()]

async def get_usage_series(db, since, bucket_seconds, buckets):
    buckets = max(1, int(buckets))
    bucket_seconds = max(1, int(bucket_seconds))
    cur = await db.execute(
        f"""SELECT CAST((ts - ?) / ? AS INTEGER) AS bucket,
                   {_USAGE_COLS}
            FROM requests
            WHERE ts >= ?
            GROUP BY bucket
            ORDER BY bucket""",
        (since, bucket_seconds, since))
    rows = [dict(r) for r in await cur.fetchall()]
    return rows


# ---------- response filter alerts ----------

async def record_response_alert(db, alert):
    import json
    ts = alert.get("ts") or time.time()
    async with write_transaction(db):
        await db.execute(
            """INSERT INTO response_alerts
               (ts, request_id, endpoint, model, node_id, node_name, stream,
                markers_json, snippet)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ts, alert.get("request_id"), alert.get("endpoint"), alert.get("model"),
             alert.get("node_id"), alert.get("node_name"), int(alert.get("stream", 0)),
             json.dumps(alert.get("markers") or [], ensure_ascii=False),
             (str(alert.get("snippet") or "")[:1000])))

def _alert_row(row):
    import json
    d = dict(row)
    markers = []
    raw = d.pop("markers_json", None)
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                markers = parsed
        except Exception:
            markers = []
    d["markers"] = markers
    d["marker_labels"] = [str(m.get("match") or m.get("pattern") or "")
                          for m in markers if isinstance(m, dict)]
    return d

async def get_response_alerts(db, since=None, limit=100):
    limit = max(1, int(limit))
    if since is not None:
        cur = await db.execute(
            "SELECT * FROM response_alerts WHERE ts >= ? ORDER BY ts DESC LIMIT ?",
            (since, limit))
    else:
        cur = await db.execute(
            "SELECT * FROM response_alerts ORDER BY ts DESC LIMIT ?", (limit,))
    return [_alert_row(r) for r in await cur.fetchall()]

async def count_response_alerts(db, since):
    cur = await db.execute(
        "SELECT COUNT(*) AS c FROM response_alerts WHERE ts >= ?", (since,))
    row = await cur.fetchone()
    return int(row["c"] if row else 0)


# ---------- node quarantine (content filter) ----------

async def save_node_quarantine(db, node_id, until, reason=None):
    async with write_transaction(db):
        await db.execute(
            """INSERT INTO node_quarantine (node_id, until, reason, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(node_id) DO UPDATE SET
                   until=excluded.until, reason=excluded.reason,
                   updated_at=excluded.updated_at""",
            (int(node_id), float(until), (str(reason)[:500] if reason else None), time.time()))

async def clear_node_quarantine(db, node_id):
    # Keep a released marker (until=0) so older alerts do not re-quarantine
    # the node on the next restart.
    async with write_transaction(db):
        await db.execute(
            """INSERT INTO node_quarantine (node_id, until, reason, updated_at)
               VALUES (?, 0, 'released', ?)
               ON CONFLICT(node_id) DO UPDATE SET
                   until=0, reason='released', updated_at=excluded.updated_at""",
            (int(node_id), time.time()))

async def get_node_quarantines(db):
    cur = await db.execute("SELECT * FROM node_quarantine")
    return [dict(r) for r in await cur.fetchall()]

async def get_recent_alert_node_ids(db, since):
    cur = await db.execute(
        """SELECT node_id, MAX(ts) AS last_ts FROM response_alerts
           WHERE ts >= ? AND node_id IS NOT NULL GROUP BY node_id""",
        (float(since),))
    return [dict(r) for r in await cur.fetchall()]
