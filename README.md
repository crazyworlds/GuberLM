<p align="center">
  <img src="app/static/logo.svg" width="360" height="80" alt="GuberLM - AI Gateway & Router">
</p>

<h1 align="center">GuberLM</h1>

<p align="center"><em>English | <a href="README.it.md">Italiano</a></em></p>

<p align="center">
  <strong>GuberLM — Orchestrator and load balancer for multi-node Ollama clusters with unified Ollama, OpenAI, and Anthropic APIs.</strong><br>
  Includes an integrated dashboard (Live and History views), SQLite state and YAML import.
</p>

> [!WARNING]
> **Before exposing GuberLM beyond `127.0.0.1`:** enable inbound authentication (`GUBERLM_API_KEY`) and upstream node TLS verification (`OLLAMA_TLS_VERIFY=true`). By default authentication is disabled and node TLS verification is off: this is acceptable for a trusted homelab/LAN, but unsafe for public or untrusted networks. See [Configuration](#configuration).

## Screenshots

The screenshots below use **demo / fictional data** (fake nodes, models and metrics) and only illustrate the dashboard.

<p align="center">
  <img src="snapshot/live.png" width="900" alt="GuberLM dashboard — Live view with nodes, active requests, throughput and recent activity (demo data)">
</p>
<p align="center"><em>Live view: online nodes, window requests, tokens, VRAM, recent activity and in-progress requests.</em></p>

<p align="center">
  <img src="snapshot/History.png" width="900" alt="GuberLM dashboard — History view with usage summary, node uptime, top models and recent requests (demo data)">
</p>
<p align="center"><em>History view: usage summary, node status history, top models and last 100 requests.</em></p>

<p align="center">
  <img src="snapshot/configuration.png" width="900" alt="GuberLM Configuration tab with nodes, model catalog and client endpoints (demo data)">
</p>
<p align="center"><em>Configuration: Ollama nodes, cluster model catalog and client endpoints.</em></p>

<p align="center">
  <img src="snapshot/settings.png" width="900" alt="GuberLM Settings tab with general and tuning parameters (demo data)">
</p>
<p align="center"><em>Settings: general and tuning parameters, applied at runtime.</em></p>

## Local quick start

```bash
pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Without `DATA_DIR`, the database is created at `<project>/data/guberlm.db`.

Open `http://127.0.0.1:8000/` for the dashboard.

## Docker

```bash
docker compose up -d --build
```

The container listens on port 8000, but `docker-compose.yml` publishes it only on `127.0.0.1:8000` (override with `GUBERLM_BIND`/`GUBERLM_PORT`, e.g. via a `.env` file). SQLite state lives in the `guberlm_data` volume mounted at `/app/data` (`DATA_DIR=/app/data`).

**Concurrency / instances**: GuberLM handles many concurrent clients in a single asyncio process (shared SQLite write connection with batched, serialized transactional writes). Read/dashboard APIs use a dedicated **read-only** connection pool (`SQLITE_READ_POOL_SIZE`, default 2) in WAL mode, so analytical queries do not block writes; request attempts are also loaded in batches to avoid N+1 queries. Routing state (in-memory nodes, catalog, in-flight, cooldowns, statistics, quarantines, active requests) is process-local: keep `--workers 1` and do not run multiple instances against the same DB; active-active clustering would require shared state or an external DB. The DB uses WAL + `synchronous=NORMAL` and `busy_timeout` to reduce I/O and absorb residual contention.

### Portability to another server
- The project contains no host IPs, hostnames or absolute host paths: UI and assets (`index.html`, `app.css`, `app.js`, `alpine.min.js`, `tailwind.min.js`) are served locally, with no CDN and no build step.
- `docker compose up -d --build` works on a clean host: on first start the DB is empty and nodes are added from the UI/API or by importing an exported YAML file.
- Compose project name: `guberlm`; the default data volume is `guberlm_data` (with `-p <project>` it becomes `<project>_data`). To migrate state too (nodes, statistics, learned limits, history), copy the Docker volume (or use YAML backup/import for nodes):
  `docker run --rm -v guberlm_data:/data -v "$PWD":/backup alpine tar czf /backup/guberlm-data.tgz -C /data .`
- There is no fixed `container_name` and no global volume name: multiple Compose instances can coexist on different hosts or with different `-p <project>` names; host bind address and port are configurable via `GUBERLM_BIND`/`GUBERLM_PORT`.
- Tests are self-contained (in-process Ollama mocks, no external files required).

## Configuration

- Adding nodes: UI or `POST /api/nodes` with `{"url": "http://host:11434", "priority": 100}`. An optional per-node `api_key` is supported (`{"api_key": "..."}`), sent upstream as `Authorization: Bearer <key>` on all calls (validation, health check, catalog, inference, pull); it can be set/removed from the UI ("API Key" on the node row) or via `PATCH /api/nodes/{id}` with `{"api_key": ""}`. API responses never expose the key, only `has_api_key: true/false`.
- YAML import: `POST /api/import/yaml` (raw YAML text or JSON `{"yaml": "..."}`). Supports `discovery.static.endpoints`, `endpoints`, `static.endpoints`; in the UI it is available at the top ("Importa YAML") and in the Nodes section ("Importa YAML Olla"), with a file picker or pasted text. It also accepts `api_key` per endpoint; if an existing node is re-imported without `api_key`, the saved key is preserved.
- YAML export: `GET /api/export/yaml` excludes API keys by default; use `GET /api/export/yaml?include_api_keys=true` to include them.
- Inbound auth on GuberLM (optional): setting `GUBERLM_API_KEY` requires `Authorization: Bearer <key>` (or the `X-API-Key` header) on all APIs (`/api/*`, `/v1/*`, `/models`, `/chat/completions`, `/metrics`); with the variable empty (default) authentication is disabled. `/`, `/static/*` and `/healthz` remain accessible without a key; the dashboard asks for the key on the first 401 and stores it in `localStorage` ("API Key" button). For Prometheus with auth enabled, use `authorization: {type: Bearer, credentials_file: ...}` or `bearer_token_file` in the scrape config.
- Runtime settings: the dashboard **Impostazioni** (Settings) tab (API `GET /api/settings`, `PATCH /api/settings`), with **Generali** (General) and **Tuning** views (internal/tuning parameters are exposed only in the latter and flagged `advanced` in the API) and collapsible sections, hot-modifies operational constants: health checks, upstream timeouts/TLS, routing and cooldowns, tokens/context, response filter, smart pull, retention and dashboard windows, worker and pull/import concurrency, SQLite tuning, logging, API limits and `GUBERLM_API_KEY`. The only sources of truth are the **database** and **environment variables**: the initial schema (migrations v5-v6) seeds and rebalances defaults into `app_settings_defaults`, runtime overrides live in `app_settings` and the audit trail in `app_settings_history`; `app/config.py` holds only bootstrap settings (`DATA_DIR`, `DB_PATH`, `HOST`, `PORT`, plus the emergency env `GUBERLM_API_KEY`). Changes apply without restart: `USER_AGENT`, upstream timeouts and `OLLAMA_TLS_VERIFY` recreate the HTTP clients toward nodes (delayed close of old ones so streams are not interrupted), SQLite writer PRAGMAs and the log level apply immediately, worker loops read new intervals on the next cycle. `SQLITE_READ_POOL_SIZE` and `SQLITE_READ_CACHE_SIZE_KB` require a restart (UI badge and `restart_required` field in the response). Precedence: DB override > environment variable > DB default; sending `null` for a key (or using ↺ in the UI) removes the override and falls back to env/DB default. Static/custom parameters (lists such as `RESPONSE_FILTER_TERMS`, `RESPONSE_FILTER_REGEXES`, `SMART_PULL_MODERN_TAGS`) have an empty default in the DB and must be configured by the operator (UI/API or env). For `GUBERLM_API_KEY` the DB value is masked in APIs, audit and default export (included only with `?include_secrets=true`); the bootstrap env key is always accepted as an emergency key.
- Settings audit and export/import: every override change records a row in `app_settings_history` (`GET /api/settings/history?limit=50`), the current version is exposed in `GET /api/settings` and `PATCH` (`version`). `GET /api/export/settings` downloads overrides as JSON (without secrets by default) and `POST /api/import/settings` applies a `{"settings": {...}}` payload atomically with the same validation as the UI (Export/Import buttons in the Settings tab).
- Priority: higher number = preferred (100 > 20). Changes are immediate and persisted.
- Default tokens: `num_predict`/`num_ctx` = 32768 when unspecified; `num_ctx` scales to 65536 (>25k estimated tokens) and 131072 (>60k). Explicit client values are respected.
- Upstream limits: 400 errors of type `num_predict`/`num_ctx` are learned per `(node, model)`, persisted in `routing_stats`, with failover to another node before a capped retry on the same node.
- Balancing: per-`(node, model)` latency-first score (TTFT log scale + tokens/s EWMA, reliability rate and a bounded priority bonus); priority, loaded models, in-flight requests and unknown/stale pairs are scored as bonuses/penalties, so a faster pair can beat a slower higher-priority node. Priority stays a strong override via `ROUTER_W_PRIORITY`.
- Upstream timeouts: inference calls use `UPSTREAM_READ_TIMEOUT` (default 600s, env override; `UPSTREAM_CONNECT_TIMEOUT` default 5s). Node health probes stay short (`check_timeout`). A timeout or network error puts the `(node, model)` pair in a 20s cooldown; if all eligible nodes are in cooldown, the 503 reports node, remaining seconds and last error. On `ConnectError`/`ConnectTimeout` a short node-level cooldown (`COOLDOWN_NODE_NETWORK_SECONDS`, default 10s) is also applied, excluding the node for all models until the next successful health check or expiry, avoiding futile attempts on other models.

## Environment variables

Operational defaults live in the DB (`app_settings_defaults`, schema v6) and can be overridden via environment (values in parentheses) or from the Settings tab / `PATCH /api/settings` (precedence: DB override > env > DB default):

<details>
<summary><strong>Full environment variable reference</strong></summary>

| Group | Variables |
|---|---|
| Core / Docker (bootstrap) | `DATA_DIR` (`<project>/data`), `HOST` (`0.0.0.0`), `PORT` (`8000`) |
| Security | `GUBERLM_API_KEY` (empty = inbound auth disabled; env key always accepted as bootstrap, DB override editable from UI/API), `LOG_LEVEL` (`INFO`) |
| Tuning / concurrency / API limits | `PULL_CONCURRENCY` (`4`), `IMPORT_CONCURRENCY` (`8`), `ZERO_SUCCESS_FAILURE_THRESHOLD` (`3`), `EWMA_ALPHA` (`0.3`), `FALLBACK_LIMIT_REDUCTION_RATIO` (`0.5`), `TOKEN_CHARS_PER_TOKEN` (`4`), `IMAGE_TOKEN_ESTIMATE` (`1024`), `API_REQUESTS_MAX_LIMIT` (`1000`), `API_ALERTS_MAX_LIMIT` (`1000`) |
| Nodes / validation | `DEFAULT_PRIORITY` (`100`), `CHECK_INTERVAL_DEFAULT` (`10`), `CHECK_TIMEOUT_DEFAULT` (`5`), `CHECK_INTERVAL_MIN` (`5`), `CHECK_INTERVAL_MAX` (`300`), `NODE_VALIDATE_TIMEOUT` (`8`), `IMPORT_VALIDATE_TIMEOUT` (`5`), `MODEL_CLASSIFY_CACHE_TTL` (`3600`), `MAX_YAML_IMPORT_BYTES` (`1048576`) |
| Upstream timeouts | `UPSTREAM_CONNECT_TIMEOUT` (`5`), `UPSTREAM_READ_TIMEOUT` (`600`), `UPSTREAM_WRITE_TIMEOUT` (`30`), `UPSTREAM_POOL_TIMEOUT` (`30`) |
| Upstream TLS | `OLLAMA_TLS_VERIFY` (`false` = certificate verification globally disabled; `true` = verification enabled and honors per-node `insecure_skip_verify`) |
| Retry / persistence | `MAX_ATTEMPTS` (`5`), `RETENTION_DAYS` (`7`), `REQUEST_CAP` (`200000`), `ATTEMPT_CAP` (`1000000`), `STATUS_EVENT_CAP` (`500000`) |
| SQLite / I/O | `SQLITE_SYNCHRONOUS` (`NORMAL`), `SQLITE_BUSY_TIMEOUT_MS` (`5000`), `SQLITE_CACHE_SIZE_KB` (`20000`), `SQLITE_WAL_AUTOCHECKPOINT` (`1000`), `SQLITE_READ_POOL_SIZE` (`2`, requires restart if changed at runtime), `SQLITE_READ_CACHE_SIZE_KB` (`8000`, requires restart if changed at runtime) |
| Live dashboard / history / metrics | `LIVE_WINDOW_SECONDS` (`30`), `LIVE_WINDOW_MAX_SECONDS` (`3600`), `HISTORY_DEFAULT_HOURS` (`24`), `HISTORY_MAX_HOURS` (`168`), `METRICS_WINDOW_SECONDS` (`300`) |
| Worker | `WORKER_HEALTH_LOOP_SECONDS` (`5`), `WORKER_CATALOG_INTERVAL_SECONDS` (`60`), `WORKER_RETENTION_INTERVAL_SECONDS` (`600`) |
| Tokens / context | `DEFAULT_NUM_PREDICT` (`32768`), `DEFAULT_NUM_CTX` (`32768`), `NUM_CTX_SCALE_THRESHOLD_1` (`25000`), `NUM_CTX_SCALE_VALUE_1` (`65536`), `NUM_CTX_SCALE_THRESHOLD_2` (`60000`), `NUM_CTX_SCALE_VALUE_2` (`131072`), `FALLBACK_MIN_NUM_PREDICT` (`128`), `FALLBACK_MIN_NUM_CTX` (`2048`) |
| Routing / cooldowns | `PREFER_LOADED_ACROSS_PRIORITIES` (`false`), `ALLOW_FREE_NODE_DOWNGRADE_ON_SATURATION` (`true`), `STRIP_THINK_BLOCKS` (`false`), `ROUTER_NEUTRAL_SUCCESS` (`0.5`), `ROUTER_SUCCESS_PRIOR` (`2`), `ROUTER_W_SUCCESS` (`0.30`), `ROUTER_W_TPS` (`0.30`), `ROUTER_W_TTFT` (`0.40`), `ROUTER_W_PRIORITY` (`0.10`), `ROUTER_TTFT_GOOD_MS` (`1000`), `ROUTER_TTFT_MAX_MS` (`120000`), `ROUTER_TPS_TARGET` (`10`), `ROUTER_UNKNOWN_SPEED` (`0.30`), `ROUTER_MIN_SAMPLES` (`2`), `ROUTER_STATS_TTL_SECONDS` (`1800`), `ROUTER_LOADED_BONUS` (`0.15`), `ROUTER_INFLIGHT_PENALTY` (`0.25`), `COOLDOWN_OOM_SECONDS` (`300`), `COOLDOWN_NETWORK_SECONDS` (`20`), `COOLDOWN_NODE_NETWORK_SECONDS` (`10`), `COOLDOWN_ERROR_SECONDS` (`15`), `COOLDOWN_RATE_LIMIT_SECONDS` (`30`), `COOLDOWN_METHOD_NOT_ALLOWED_SECONDS` (`60`) |
| Smart pull | `SMART_MIN_OLLAMA_VERSION` (`0.40.0`), `SMART_PULL_SMALL_PROFILE_GB` (`8`), `SMART_PULL_LARGE_PARAM_B` (`27`), `SMART_PULL_OOM_PARAM_RATIO` (`0.8`), `SMART_PULL_MODERN_TAGS` (empty) |
| Response filter | `RESPONSE_FILTER_ENABLED` (`true`), `RESPONSE_FILTER_BLOCK` (`true`), `RESPONSE_FILTER_QUARANTINE_SECONDS` (`21600`), `RESPONSE_FILTER_STREAM_PREFIX_CHARS` (`512`), `RESPONSE_FILTER_TERMS` (empty), `RESPONSE_FILTER_REGEXES` (empty), `RESPONSE_FILTER_MAX_CHARS` (`200000`) |
| Compose (host) | `GUBERLM_BIND` (`127.0.0.1`), `GUBERLM_PORT` (`8000`) |

SQL schema: current version is `database.SCHEMA_VERSION` (6), stored in SQLite `PRAGMA user_version` with history in `schema_migrations` (`version`, `description`, `applied_at`); v3 adds `app_settings` (runtime overrides), v4 `app_settings_history` (audit), v5 `app_settings_defaults` and the initial seed of all defaults (static/custom lists are empty), v6 rebalances the latency-first routing defaults and seeds the new routing settings. On startup `init_db()` transactionally applies only migrations newer than the stored version, loads defaults and overrides from the DB and applies PRAGMAs; `GET /healthz` exposes `schema_version`. To change the schema: bump `SCHEMA_VERSION` and add an entry to `MIGRATIONS` (migrations must be idempotent).

</details>

## Main APIs

- Ollama: `GET /api/version`, `GET /api/tags`, `GET /api/ps`, `POST /api/chat`, `POST /api/generate`, `POST /api/embed`, `POST /api/embeddings`
- OpenAI: `GET /v1/models` (and `/models`), `POST /v1/chat/completions` (and `/chat/completions`), `POST /v1/embeddings` (and `/embeddings`)
- Anthropic: `POST /v1/messages` (and `/anthropic/v1/messages`)
- Management: `/api/nodes`, `/api/nodes/{id}/quarantine` (DELETE), `/api/nodes/remove-offline`, `/api/nodes/degrade-zero`, `/api/nodes/remove-zero`, `/api/models/pull|delete|unload|override`, `/api/import/yaml`, `/api/export/yaml`, `/api/settings` (GET/PATCH), `/api/settings/history`, `/api/export/settings`, `/api/import/settings`, `/api/dashboard`, `/api/live`, `/api/history`, `/api/requests`, `/api/alerts`, `/healthz`
- Monitoring: `GET /metrics` in Prometheus 0.0.4 text format (or OpenMetrics 1.0.0 with `Accept: application/openmetrics-text`)
- Node validation: `/api/version` must return JSON with a non-empty string `version` and `/api/tags` JSON with a `models` list; HTTP 200 HTML or non-conforming JSON are rejected on add/import and the worker marks the node offline without updating the catalog.
- 0% nodes: `Declassa Nodi 0%` lowers to priority 10 nodes with at least 3 failures and 0 successes; `Elimina Nodi 0%` (or `DELETE /api/nodes/zero`) removes them from SQLite and memory.
- YAML import/export: export generates a re-importable file (file picker or text in the UI, or `POST /api/import/yaml`); includes URL, name, priority, `insecure_skip_verify`, `check_interval` and `check_timeout` (plus `api_key` only with `?include_api_keys=true`).
- Per-node records: `/api/dashboard` includes `node_performance` with best tok/s and best TTFT (per model), empirical VRAM/RAM peaks from `/api/ps`, number of models with real successes (`models_ok_count`), top model by successes (`top_model`) and reliability; records are monotonic and persisted in `node_metrics`/`routing_stats`.
- Response filter (`RESPONSE_FILTER_*`): analyzes response text from native and OpenAI APIs (streaming and non-streaming, including across chunks) looking for configurable terms/patterns. By default `RESPONSE_FILTER_TERMS` and `RESPONSE_FILTER_REGEXES` are empty (no active filter): high-specificity terms/regexes must be configured by the operator in Settings/DB or via env. With `RESPONSE_FILTER_BLOCK=true` (default) a suspicious response is not delivered: the proxy fails over to another node; when streaming it buffers a short prefix (`RESPONSE_FILTER_STREAM_PREFIX_CHARS`) before sending any chunk. The node that produced the response is **quarantined** for `RESPONSE_FILTER_QUARANTINE_SECONDS` (default 6 hours) and excluded from balancing; quarantine is persisted in `node_quarantine` and restored on restart. With `RESPONSE_FILTER_BLOCK=false` the filter becomes passive (alerts only). Every match is recorded in `response_alerts` and logs, visible in Live/History cards and via `GET /api/alerts`; quarantine can be released with `DELETE /api/nodes/{id}/quarantine`. Alerts follow `RETENTION_DAYS`.
- Dashboard split into two views:
  - **Live** (`GET /api/live?window=30`): window selectable in the UI among `30s`, `60s`, `5 min`, `15 min`, `30 min`, `1 hour` (max `LIVE_WINDOW_MAX_SECONDS`, default 3600s) with active in-flight requests (endpoint/model/node/time), concurrency peak/average and requests started per bucket (even after completion), completed requests, tokens and tok/s, success rate, chart with adaptive buckets (1s/5s/15s/30s/60s), node status and latency, used models and cooldowns. Auto-refresh selectable among `3s`, `5s` and `1 min`; `1 min` is disabled if the window is shorter than 1 minute.
  - **History** (`GET /api/history?hours=24`): 1h/6h/24h/7d intervals with dynamic buckets, usage summary (requests, success rate, tokens, latency/TTFT, tok/s, failovers), usage chart, node status history (uptime, checks, latency, offline transitions), recent state changes, top models, historical records and last 100 requests. Health checks are recorded in `node_status_events` and rotated with `RETENTION_DAYS`.
- Multi-node pull with smart filter (default): skips nodes with insufficient estimated capacity/VRAM and, for models containing a tag from `SMART_PULL_MODERN_TAGS` (empty by default, configurable), nodes with an outdated Ollama version; `{"force_all": true}` forces all nodes. Version threshold configurable via `SMART_MIN_OLLAMA_VERSION` (DB default `0.40.0`). Capacity estimation uses persisted data (no extra probes): largest model known on the node, empirical VRAM peaks in `node_metrics` (a node that already held a large model in VRAM is not considered "small profile") and OOM history per model/size also inferred from other nodes' catalogs.

## Prometheus / OpenMetrics metrics (`GET /metrics`)

The `GET /metrics` endpoint exposes cluster state in text format, designed for Prometheus/Grafana/Alertmanager. It requires no SQLite schema changes or writes: it uses in-memory state (nodes, routing, in-flight, cooldowns, quarantines, per-node/model statistics) and read-only queries from the SQLite read-only pool for sliding-window aggregates and alert counts.

<details>
<summary><strong>Metrics reference and scrape example</strong></summary>

Format negotiated via the `Accept` header: `text/plain; version=0.0.4` (default) or `application/openmetrics-text; version=1.0.0` (with trailing `# EOF` and counters using the family name without `_total` suffix). Counters expose the `_total` suffix.

Main metrics (all prefixed `guberlm_`, labels `node_id`/`node_name` and, per model, `model`):

- Cluster: `guberlm_up`, `guberlm_nodes_total|enabled|online|offline|quarantined`, `guberlm_in_flight`, `guberlm_loaded_models|instances`, `guberlm_loaded_vram_bytes`, `guberlm_catalog_models`
- Sliding window (`METRICS_WINDOW_SECONDS`, default 300s): `guberlm_requests_window`, `guberlm_requests_errors_window`, `guberlm_requests_success_rate_window`, `guberlm_requests_failovers_window`, `guberlm_request_latency_ms_avg`, `guberlm_request_ttft_ms_avg`, `guberlm_tokens_per_sec`, and per-node equivalents (`guberlm_node_*_window`, `guberlm_node_latency_ms_avg`, `guberlm_node_ttft_ms_avg`, `guberlm_node_tokens_per_sec`)
- Nodes: `guberlm_node_info`, `guberlm_node_online`, `guberlm_node_enabled`, `guberlm_node_in_flight`, `guberlm_node_latency_ms`, `guberlm_node_last_check_timestamp_seconds`, `guberlm_node_models_total`, `guberlm_node_models_loaded`, `guberlm_node_vram_loaded_bytes`, `guberlm_node_cooldown_seconds`, `guberlm_node_cooldown_models`
- Quarantines and alerts: `guberlm_node_quarantined`, `guberlm_node_quarantine_remaining_seconds`, `guberlm_nodes_quarantined`, `guberlm_alerts_total`, `guberlm_alerts_window`
- Per-node/model errors and performance (in-memory EWMA): `guberlm_node_successes_total`, `guberlm_node_errors_total`, `guberlm_node_model_successes_total`, `guberlm_node_model_errors_total`, `guberlm_node_model_ttft_ms`, `guberlm_node_model_tokens_per_sec`, `guberlm_node_model_cooldown_seconds`

Example Prometheus scrape:

```yaml
scrape_configs:
  - job_name: guberlm
    metrics_path: /metrics
    static_configs:
      - targets: ["127.0.0.1:8000"]
    # With GUBERLM_API_KEY set:
    # authorization:
    #   type: Bearer
    #   credentials_file: /etc/prometheus/guberlm_token
```

</details>

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

Tests use in-process fake Ollama servers; they do not load real models into VRAM. If `node` is available, the suite also runs `node --check` on `app/static/app.js` and verifies that the Alpine factory `app()` initializes correctly; without Node the test is skipped.

## License

Copyright (C) 2026 crazyworlds

This project is distributed under the **GNU Affero General Public License v3.0** (AGPL-3.0). See the [`LICENSE`](LICENSE) file for the full text. In short: you may use, study, modify and redistribute the software, provided modified versions remain under the same license and anyone interacting with them over a network can obtain the source code.

Third-party dependencies and assets (Alpine.js, Tailwind CSS) are distributed under the MIT license; their respective copyright notices remain valid.
