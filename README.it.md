<p align="center">
  <img src="app/static/logo.svg" width="360" height="80" alt="GuberLM - AI Gateway & Router">
</p>

<h1 align="center">GuberLM</h1>

<p align="center"><em><a href="README.md">English</a> | Italiano</em></p>

<p align="center">
  <strong>GuberLM — Orchestratore e load balancer per cluster Ollama multi-nodo con API Ollama, OpenAI e Anthropic unificate.</strong><br>
  Include dashboard integrata (vista Live e Storico), stato SQLite e import YAML.
</p>

> [!WARNING]
> **Prima di esporre GuberLM oltre `127.0.0.1`:** abilitare l'autenticazione in ingresso (`GUBERLM_API_KEY`) e la verifica TLS verso i nodi upstream (`OLLAMA_TLS_VERIFY=true`). Di default l'autenticazione è disabilitata e la verifica TLS dei nodi è spenta: accettabile in un homelab/LAN fidato, non su reti pubbliche o non fidate. Vedi [Configurazione](#configurazione).

## Schermate

Le schermate qui sotto usano **dati demo / fittizi** (nodi, modelli e metriche inventati) e servono solo a illustrare la dashboard.

<p align="center">
  <img src="snapshot/live.png" width="900" alt="Dashboard GuberLM — vista Live con nodi, richieste attive, throughput e attività recente (dati demo)">
</p>
<p align="center"><em>Vista Live: nodi online, richieste nella finestra, token, VRAM, attività recente e richieste in corso.</em></p>

<p align="center">
  <img src="snapshot/History.png" width="900" alt="Dashboard GuberLM — vista Storico con riepilogo uso, uptime nodi, top modelli e richieste recenti (dati demo)">
</p>
<p align="center"><em>Vista Storico: riepilogo uso, storico stato nodi, top modelli e ultime 100 richieste.</em></p>

<p align="center">
  <img src="snapshot/configuration.png" width="900" alt="Scheda Configurazione di GuberLM con nodi, catalogo modelli ed endpoint client (dati demo)">
</p>
<p align="center"><em>Configurazione: nodi Ollama, catalogo modelli del cluster ed endpoint per i client.</em></p>

<p align="center">
  <img src="snapshot/settings.png" width="900" alt="Scheda Impostazioni di GuberLM con parametri generali e di tuning (dati demo)">
</p>
<p align="center"><em>Impostazioni: parametri generali e di tuning, applicati a runtime.</em></p>

## Avvio locale

```bash
pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Senza `DATA_DIR`, il database viene creato in `<progetto>/data/guberlm.db`.

Aprire `http://127.0.0.1:8000/` per la dashboard.

## Docker

```bash
docker compose up -d --build
```

Il container ascolta sulla 8000 ma `docker-compose.yml` pubblica solo su `127.0.0.1:8000` (override con `GUBERLM_BIND`/`GUBERLM_PORT`, ad esempio in un `.env`). Lo stato SQLite è nel volume `guberlm_data` montato su `/app/data` (`DATA_DIR=/app/data`).

**Concorrenza / istanze**: GuberLM gestisce molti client concorrenti in un singolo processo asyncio (connessione SQLite di scrittura condivisa con scritture raggruppate in transazione e serializzate). Le API di lettura/dashboard usano un pool di connessioni **read-only** dedicate (`SQLITE_READ_POOL_SIZE`, default 2) in WAL, così le query analitiche non bloccano le scritture; anche gli attempt delle richieste vengono caricati in batch per evitare N+1. Lo stato di routing (nodi in memoria, catalogo, in-flight, cooldown, statistiche, quarantene, richieste attive) è locale al processo: mantenere `--workers 1` e non avviare più istanze sullo stesso DB; per un cluster attivo-active servirebbe uno stato condiviso/DB esterno. Il DB usa WAL + `synchronous=NORMAL` e `busy_timeout` per ridurre l'I/O e assorbire contesa residua.

### Portabilità su un altro server
- Il progetto non contiene IP, hostname o path assoluti dell'host: UI e asset (`index.html`, `app.css`, `app.js`, `alpine.min.js`, `tailwind.min.js`) sono serviti localmente, senza CDN e senza build step.
- `docker compose up -d --build` funziona su un host pulito: al primo avvio il DB è vuoto e i nodi si aggiungono da UI/API o importando un YAML esportato.
- Nome progetto Compose: `guberlm`; il volume dati predefinito è `guberlm_data` (con `-p <progetto>` diventa `<progetto>_data`). Per migrare anche lo stato (nodi, statistiche, limiti appresi, storico), copiare il volume Docker (o usare backup/import YAML per i nodi):
  `docker run --rm -v guberlm_data:/data -v "$PWD":/backup alpine tar czf /backup/guberlm-data.tgz -C /data .`
- Non c'è un `container_name` fisso né un nome di volume globale: più istanze Compose possono coesistere su host diversi o con `-p <progetto>` diverso; bind e porta host sono configurabili con `GUBERLM_BIND`/`GUBERLM_PORT`.
- I test sono autosufficienti (mock Ollama in-process, nessun file esterno richiesto).

## Configurazione

- Aggiunta nodi: UI oppure `POST /api/nodes` con `{"url": "http://host:11434", "priority": 100}`. È supportata una `api_key` opzionale per nodo (`{"api_key": "..."}`), inviata all'upstream come `Authorization: Bearer <key>` su tutte le chiamate (validazione, health check, catalogo, inferenza, pull); può essere impostata/rimossa da UI (“API Key” sulla riga del nodo) o via `PATCH /api/nodes/{id}` con `{"api_key": ""}`. Le risposte API non espongono mai la chiave, solo `has_api_key: true/false`.
- Import YAML: `POST /api/import/yaml` (testo YAML raw oppure JSON `{"yaml": "..."}`). Supporta `discovery.static.endpoints`, `endpoints`, `static.endpoints`; nella UI è disponibile in alto (“Importa YAML”) e nella sezione Nodi (“Importa YAML Olla”), con file picker o incolla testo. Accetta anche `api_key` per endpoint; se un nodo già esistente viene reimportato senza `api_key`, la chiave salvata viene mantenuta.
- Export YAML: `GET /api/export/yaml` non include le API key per default; per includerle usare `GET /api/export/yaml?include_api_keys=true`.
- Auth in ingresso su GuberLM (opzionale): impostare `GUBERLM_API_KEY` abilita la richiesta di `Authorization: Bearer <key>` (oppure header `X-API-Key`) su tutte le API (`/api/*`, `/v1/*`, `/models`, `/chat/completions`, `/metrics`); con la variabile vuota (default) l'autenticazione è disabilitata. Restano accessibili senza chiave `/`, `/static/*` e `/healthz`; la dashboard chiede la chiave al primo 401 e la salva in `localStorage` (pulsante “API Key”). Per Prometheus, con auth attiva, usare `authorization: {type: Bearer, credentials_file: ...}` oppure `bearer_token_file` nello scrape config.
- Impostazioni runtime: la scheda **Impostazioni** della dashboard (API `GET /api/settings`, `PATCH /api/settings`), con viste **Generali** e **Tuning** (i parametri interni/di tuning sono esposti solo nella seconda e marcati `advanced` in API) e sezioni collassabili, modifica a caldo le costanti operative: health check, timeout/TLS upstream, routing e cooldown, token/contesto, filtro risposte, smart pull, retention e finestre dashboard, worker e concorrenza pull/import, tuning SQLite, logging, limiti API e `GUBERLM_API_KEY`. Le uniche fonti di verità sono il **database** e le **variabili d'ambiente**: lo schema iniziale (migrazioni v5-v6) semina e ribilancia i default in `app_settings_defaults`, gli override runtime sono in `app_settings` e l'audit in `app_settings_history`; `app/config.py` contiene solo il bootstrap (`DATA_DIR`, `DB_PATH`, `HOST`, `PORT`, più `GUBERLM_API_KEY` env di emergenza). Le modifiche si applicano senza riavvio: `USER_AGENT`, timeout upstream e `OLLAMA_TLS_VERIFY` ricreano i client HTTP verso i nodi (chiusura ritardata dei vecchi per non interrompere gli stream), i PRAGMA writer SQLite e il livello log si applicano subito, i loop del worker leggono i nuovi intervalli al giro successivo. `SQLITE_READ_POOL_SIZE` e `SQLITE_READ_CACHE_SIZE_KB` richiedono un riavvio (badge in UI e campo `restart_required` nella risposta). Precedenza: override DB > variabile d'ambiente > default DB; inviare `null` per una chiave (o usare ↺ nella UI) rimuove l'override e torna a env/default DB. I parametri statici/custom (liste come `RESPONSE_FILTER_TERMS`, `RESPONSE_FILTER_REGEXES`, `SMART_PULL_MODERN_TAGS`) hanno default vuoto nel DB e vanno configurati dall'operatore (UI/API o env). Per `GUBERLM_API_KEY` il valore in DB è mascherato nelle API, nell'audit e nell'export di default (incluso solo con `?include_secrets=true`); la chiave env di bootstrap resta sempre accettata come chiave di emergenza.
- Audit ed export/import impostazioni: ogni modifica a un override registra una riga in `app_settings_history` (`GET /api/settings/history?limit=50`), la versione corrente è esposta in `GET /api/settings` e `PATCH` (`version`). `GET /api/export/settings` scarica gli override in JSON (senza segreti di default) e `POST /api/import/settings` applica un payload `{"settings": {...}}` in modo atomico con la stessa validazione della UI (pulsanti Esporta/Importa nella scheda Impostazioni).
- Priorità: numero più alto = preferito (100 > 20). Le modifiche sono immediate e persistite.
- Token di default: `num_predict`/`num_ctx` = 32768 se non specificati; `num_ctx` scala a 65536 (>25k token stimati) e 131072 (>60k). I valori espliciti del client sono rispettati.
- Limiti upstream: i 400 di tipo `num_predict`/`num_ctx` vengono appresi per `(nodo, modello)`, persistiti in `routing_stats`, con failover su altro nodo prima del retry capped sullo stesso nodo.
- Bilanciamento: punteggio latency-first per `(nodo, modello)` (TTFT in scala log + EWMA token/s, tasso di successo e bonus priorità limitato); priorità, modello caricato, richieste in-flight e coppie sconosciute/stantie sono bonus/penalità, quindi una coppia più veloce può battere un nodo più lento con priorità maggiore. La priorità resta un override forte tramite `ROUTER_W_PRIORITY`.
- Timeout upstream: le chiamate di inferenza usano `UPSTREAM_READ_TIMEOUT` (default 600s, override via env; `UPSTREAM_CONNECT_TIMEOUT` default 5s). I probe di salute dei nodi restano brevi (`check_timeout`). Un timeout o errore di rete mette la coppia `(nodo, modello)` in cooldown 20s; se tutti i nodi eleggibili sono in cooldown la 503 riporta nodo, secondi rimanenti e ultimo errore. In caso di `ConnectError`/`ConnectTimeout` viene applicato anche un cooldown breve a livello di nodo (`COOLDOWN_NODE_NETWORK_SECONDS`, default 10s) che esclude il nodo per tutti i modelli fino al prossimo health check riuscito o alla scadenza, evitando tentativi a vuoto su altri modelli.

## Variabili d'ambiente

I default operativi sono nel DB (`app_settings_defaults`, schema v6) e sono sovrascrivibili via ambiente (valori tra parentesi) oppure dalla scheda Impostazioni / `PATCH /api/settings` (precedenza: override DB > env > default DB):

<details>
<summary><strong>Riferimento completo variabili d'ambiente</strong></summary>

| Gruppo | Variabili |
|---|---|
| Core / Docker (bootstrap) | `DATA_DIR` (`<progetto>/data`), `HOST` (`0.0.0.0`), `PORT` (`8000`) |
| Sicurezza | `GUBERLM_API_KEY` (vuoto = auth in ingresso disabilitata; chiave env sempre accettata come bootstrap, override DB modificabile da UI/API), `LOG_LEVEL` (`INFO`) |
| Tuning / concorrenza / limiti API | `PULL_CONCURRENCY` (`4`), `IMPORT_CONCURRENCY` (`8`), `ZERO_SUCCESS_FAILURE_THRESHOLD` (`3`), `EWMA_ALPHA` (`0.3`), `FALLBACK_LIMIT_REDUCTION_RATIO` (`0.5`), `TOKEN_CHARS_PER_TOKEN` (`4`), `IMAGE_TOKEN_ESTIMATE` (`1024`), `API_REQUESTS_MAX_LIMIT` (`1000`), `API_ALERTS_MAX_LIMIT` (`1000`) |
| Nodi / validazione | `DEFAULT_PRIORITY` (`100`), `CHECK_INTERVAL_DEFAULT` (`10`), `CHECK_TIMEOUT_DEFAULT` (`5`), `CHECK_INTERVAL_MIN` (`5`), `CHECK_INTERVAL_MAX` (`300`), `NODE_VALIDATE_TIMEOUT` (`8`), `IMPORT_VALIDATE_TIMEOUT` (`5`), `MODEL_CLASSIFY_CACHE_TTL` (`3600`), `MAX_YAML_IMPORT_BYTES` (`1048576`) |
| Timeout upstream | `UPSTREAM_CONNECT_TIMEOUT` (`5`), `UPSTREAM_READ_TIMEOUT` (`600`), `UPSTREAM_WRITE_TIMEOUT` (`30`), `UPSTREAM_POOL_TIMEOUT` (`30`) |
| TLS upstream | `OLLAMA_TLS_VERIFY` (`false` = verifica certificati disabilitata globalmente; `true` = verifica abilitata e rispetta `insecure_skip_verify` per nodo) |
| Retry / persistenza | `MAX_ATTEMPTS` (`5`), `RETENTION_DAYS` (`7`), `REQUEST_CAP` (`200000`), `ATTEMPT_CAP` (`1000000`), `STATUS_EVENT_CAP` (`500000`) |
| SQLite / I/O | `SQLITE_SYNCHRONOUS` (`NORMAL`), `SQLITE_BUSY_TIMEOUT_MS` (`5000`), `SQLITE_CACHE_SIZE_KB` (`20000`), `SQLITE_WAL_AUTOCHECKPOINT` (`1000`), `SQLITE_READ_POOL_SIZE` (`2`, richiede riavvio se cambiato a runtime), `SQLITE_READ_CACHE_SIZE_KB` (`8000`, richiede riavvio se cambiato a runtime) |
| Dashboard live / storico / metriche | `LIVE_WINDOW_SECONDS` (`30`), `LIVE_WINDOW_MAX_SECONDS` (`3600`), `HISTORY_DEFAULT_HOURS` (`24`), `HISTORY_MAX_HOURS` (`168`), `METRICS_WINDOW_SECONDS` (`300`) |
| Worker | `WORKER_HEALTH_LOOP_SECONDS` (`5`), `WORKER_CATALOG_INTERVAL_SECONDS` (`60`), `WORKER_RETENTION_INTERVAL_SECONDS` (`600`) |
| Token / contesto | `DEFAULT_NUM_PREDICT` (`32768`), `DEFAULT_NUM_CTX` (`32768`), `NUM_CTX_SCALE_THRESHOLD_1` (`25000`), `NUM_CTX_SCALE_VALUE_1` (`65536`), `NUM_CTX_SCALE_THRESHOLD_2` (`60000`), `NUM_CTX_SCALE_VALUE_2` (`131072`), `FALLBACK_MIN_NUM_PREDICT` (`128`), `FALLBACK_MIN_NUM_CTX` (`2048`) |
| Routing / cooldown | `PREFER_LOADED_ACROSS_PRIORITIES` (`false`), `ALLOW_FREE_NODE_DOWNGRADE_ON_SATURATION` (`true`), `STRIP_THINK_BLOCKS` (`false`), `ROUTER_NEUTRAL_SUCCESS` (`0.5`), `ROUTER_SUCCESS_PRIOR` (`2`), `ROUTER_W_SUCCESS` (`0.30`), `ROUTER_W_TPS` (`0.30`), `ROUTER_W_TTFT` (`0.40`), `ROUTER_W_PRIORITY` (`0.10`), `ROUTER_TTFT_GOOD_MS` (`1000`), `ROUTER_TTFT_MAX_MS` (`120000`), `ROUTER_TPS_TARGET` (`10`), `ROUTER_UNKNOWN_SPEED` (`0.30`), `ROUTER_MIN_SAMPLES` (`2`), `ROUTER_STATS_TTL_SECONDS` (`1800`), `ROUTER_LOADED_BONUS` (`0.15`), `ROUTER_INFLIGHT_PENALTY` (`0.25`), `COOLDOWN_OOM_SECONDS` (`300`), `COOLDOWN_NETWORK_SECONDS` (`20`), `COOLDOWN_NODE_NETWORK_SECONDS` (`10`), `COOLDOWN_ERROR_SECONDS` (`15`), `COOLDOWN_RATE_LIMIT_SECONDS` (`30`), `COOLDOWN_METHOD_NOT_ALLOWED_SECONDS` (`60`) |
| Smart pull | `SMART_MIN_OLLAMA_VERSION` (`0.40.0`), `SMART_PULL_SMALL_PROFILE_GB` (`8`), `SMART_PULL_LARGE_PARAM_B` (`27`), `SMART_PULL_OOM_PARAM_RATIO` (`0.8`), `SMART_PULL_MODERN_TAGS` (vuoto) |
| Filtro risposte | `RESPONSE_FILTER_ENABLED` (`true`), `RESPONSE_FILTER_BLOCK` (`true`), `RESPONSE_FILTER_QUARANTINE_SECONDS` (`21600`), `RESPONSE_FILTER_STREAM_PREFIX_CHARS` (`512`), `RESPONSE_FILTER_TERMS` (vuoto), `RESPONSE_FILTER_REGEXES` (vuoto), `RESPONSE_FILTER_MAX_CHARS` (`200000`) |
| Compose (host) | `GUBERLM_BIND` (`127.0.0.1`), `GUBERLM_PORT` (`8000`) |

Schema SQL: la versione corrente è `database.SCHEMA_VERSION` (6), salvata in SQLite in `PRAGMA user_version` e con storico in `schema_migrations` (`version`, `description`, `applied_at`); la v3 aggiunge `app_settings` (override runtime), la v4 `app_settings_history` (audit), la v5 `app_settings_defaults` e il seed iniziale di tutti i default (le liste statiche/custom sono vuote), la v6 ribilancia i default di routing latency-first e semina le nuove impostazioni di routing. All'avvio `init_db()` applica in transazione solo le migrazioni con versione superiore a quella trovata, carica default e override dal DB e applica i PRAGMA; `GET /healthz` espone `schema_version`. Per modificare lo schema: incrementare `SCHEMA_VERSION` e aggiungere una voce a `MIGRATIONS` (le migrazioni devono essere idempotenti).

</details>

## API principali

- Ollama: `GET /api/version`, `GET /api/tags`, `GET /api/ps`, `POST /api/chat`, `POST /api/generate`, `POST /api/embed`, `POST /api/embeddings`
- OpenAI: `GET /v1/models` (e `/models`), `POST /v1/chat/completions` (e `/chat/completions`), `POST /v1/embeddings` (e `/embeddings`)
- Anthropic: `POST /v1/messages` (e `/anthropic/v1/messages`)
- Gestione: `/api/nodes`, `/api/nodes/{id}/quarantine` (DELETE), `/api/nodes/remove-offline`, `/api/nodes/degrade-zero`, `/api/nodes/remove-zero`, `/api/models/pull|delete|unload|override`, `/api/import/yaml`, `/api/export/yaml`, `/api/settings` (GET/PATCH), `/api/settings/history`, `/api/export/settings`, `/api/import/settings`, `/api/dashboard`, `/api/live`, `/api/history`, `/api/requests`, `/api/alerts`, `/healthz`
- Monitoraggio: `GET /metrics` in formato testuale Prometheus 0.0.4 (oppure OpenMetrics 1.0.0 con `Accept: application/openmetrics-text`)
- Validazione nodi: `/api/version` deve restituire JSON con `version` stringa non vuota e `/api/tags` JSON con `models` lista; HTML 200 o JSON non conformi vengono rifiutati in aggiunta/import e il worker marca il nodo offline senza aggiornare il catalogo.
- Nodi 0%: `Declassa Nodi 0%` porta a priorità 10 i nodi con almeno 3 fallimenti e 0 successi; `Elimina Nodi 0%` (o `DELETE /api/nodes/zero`) li rimuove da SQLite e memoria.
- Import/export YAML: l'export genera un file reimportabile (file picker o testo nella UI, oppure `POST /api/import/yaml`); include URL, nome, priorità, `insecure_skip_verify`, `check_interval` e `check_timeout` (più `api_key` solo con `?include_api_keys=true`).
- Record per nodo: `/api/dashboard` include `node_performance` con miglior tok/s e miglior TTFT (per modello), picchi empirici VRAM/RAM ricavati da `/api/ps`, numero di modelli con successi reali (`models_ok_count`), modello con più successi (`top_model`) e affidabilità; i record sono monotoni e persistiti in `node_metrics`/`routing_stats`.
- Filtro risposte (`RESPONSE_FILTER_*`): analizza il testo delle risposte native e OpenAI (streaming e non-streaming, anche attraverso chunk) cercando termini/pattern configurabili. Di default le liste `RESPONSE_FILTER_TERMS` e `RESPONSE_FILTER_REGEXES` sono vuote (nessun filtro attivo): i termini/regex ad alta specificità vanno configurati dall'operatore in Impostazioni/DB o via env. Con `RESPONSE_FILTER_BLOCK=true` (default) la risposta sospetta non viene consegnata: il proxy fa failover su un altro nodo; in streaming bufferizza un breve prefisso (`RESPONSE_FILTER_STREAM_PREFIX_CHARS`) prima di inviare qualsiasi chunk. Il nodo che ha prodotto la risposta viene messo in **quarantena** per `RESPONSE_FILTER_QUARANTINE_SECONDS` (default 6 ore) ed escluso dal bilanciamento; la quarantena è persistita in `node_quarantine` e viene ripristinata al riavvio. Con `RESPONSE_FILTER_BLOCK=false` il filtro torna passivo (solo avvisi). Ogni match è registrato in `response_alerts` e nei log, visibile nelle card Live/Storico e via `GET /api/alerts`; la quarantena può essere rilasciata con `DELETE /api/nodes/{id}/quarantine`. Gli avvisi seguono `RETENTION_DAYS`.
- Dashboard divisa in due viste:
  - **Live** (`GET /api/live?window=30`): finestra selezionabile dalla UI tra `30s`, `60s`, `5 min`, `15 min`, `30 min`, `1 ora` (max `LIVE_WINDOW_MAX_SECONDS`, default 3600s) con richieste attive in corso (endpoint/modello/nodo/tempo), picco/media concorrenza e richieste avviate per bucket (anche dopo la chiusura della richiesta), richieste completate, token e tok/s, success rate, grafico con bucket adattivi (1s/5s/15s/30s/60s), stato e latenza dei nodi, modelli usati e cooldown. Il refresh automatico è selezionabile tra `3s`, `5s` e `1 min`; `1 min` è disabilitato se la finestra è inferiore a 1 minuto.
  - **Storico** (`GET /api/history?hours=24`): intervalli 1h/6h/24h/7g con bucket dinamici, riepilogo uso (richieste, success rate, token, latenza/TTFT, tok/s, failover), grafico utilizzo, storico stato nodi (uptime, check, latenza, transizioni offline), cambi di stato recenti, top modelli, record storici e ultime 100 richieste. I check di salute vengono registrati in `node_status_events` e ruotati con `RETENTION_DAYS`.
- Pull multi-nodo con smart filter (default): salta nodi con capacità/VRAM stimata insufficiente e, per i modelli che contengono un tag di `SMART_PULL_MODERN_TAGS` (default vuoto, configurabile), i nodi con versione Ollama obsoleta; `{"force_all": true}` forza tutti i nodi. Soglia versione configurabile con `SMART_MIN_OLLAMA_VERSION` (default DB `0.40.0`). La stima di capacità usa dati persistiti (nessun probe extra): modello più grande noto sul nodo, picchi empirici VRAM in `node_metrics` (un nodo che ha già tenuto in VRAM un modello grande non viene considerato "small profile") e storico OOM per modello/dimensione anche ricavata dal catalogo degli altri nodi.

## Metriche Prometheus / OpenMetrics (`GET /metrics`)

L'endpoint `GET /metrics` espone lo stato del cluster in formato testuale, pensato per Prometheus/Grafana/Alertmanager. Non richiede modifiche allo schema SQLite né scritture: usa lo stato in memoria (nodi, routing, in-flight, cooldown, quarantene, statistiche per nodo/modello) e query di sola lettura dal pool SQLite read-only per gli aggregati della finestra scorrevole e il conteggio degli alert.

<details>
<summary><strong>Riferimento metriche ed esempio di scrape</strong></summary>

Formato negoziato tramite header `Accept`: `text/plain; version=0.0.4` (default) oppure `application/openmetrics-text; version=1.0.0` (con `# EOF` finale e counter col nome famiglia senza suffisso `_total`). I counter espongono il suffisso `_total`.

Metriche principali (tutte con prefisso `guberlm_`, label `node_id`/`node_name` e, per modello, `model`):

- Cluster: `guberlm_up`, `guberlm_nodes_total|enabled|online|offline|quarantined`, `guberlm_in_flight`, `guberlm_loaded_models|instances`, `guberlm_loaded_vram_bytes`, `guberlm_catalog_models`
- Finestra scorrevole (`METRICS_WINDOW_SECONDS`, default 300s): `guberlm_requests_window`, `guberlm_requests_errors_window`, `guberlm_requests_success_rate_window`, `guberlm_requests_failovers_window`, `guberlm_request_latency_ms_avg`, `guberlm_request_ttft_ms_avg`, `guberlm_tokens_per_sec`, e gli analoghi per nodo (`guberlm_node_*_window`, `guberlm_node_latency_ms_avg`, `guberlm_node_ttft_ms_avg`, `guberlm_node_tokens_per_sec`)
- Nodi: `guberlm_node_info`, `guberlm_node_online`, `guberlm_node_enabled`, `guberlm_node_in_flight`, `guberlm_node_latency_ms`, `guberlm_node_last_check_timestamp_seconds`, `guberlm_node_models_total`, `guberlm_node_models_loaded`, `guberlm_node_vram_loaded_bytes`, `guberlm_node_cooldown_seconds`, `guberlm_node_cooldown_models`
- Quarantene e alert: `guberlm_node_quarantined`, `guberlm_node_quarantine_remaining_seconds`, `guberlm_nodes_quarantined`, `guberlm_alerts_total`, `guberlm_alerts_window`
- Errori e prestazioni per nodo/modello (EWMA in memoria): `guberlm_node_successes_total`, `guberlm_node_errors_total`, `guberlm_node_model_successes_total`, `guberlm_node_model_errors_total`, `guberlm_node_model_ttft_ms`, `guberlm_node_model_tokens_per_sec`, `guberlm_node_model_cooldown_seconds`

Esempio di scrape Prometheus:

```yaml
scrape_configs:
  - job_name: guberlm
    metrics_path: /metrics
    static_configs:
      - targets: ["127.0.0.1:8000"]
    # Con GUBERLM_API_KEY impostata:
    # authorization:
    #   type: Bearer
    #   credentials_file: /etc/prometheus/guberlm_token
```

</details>

## Test

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

I test usano server Ollama finti in-process; non caricano modelli reali in VRAM. Se `node` è disponibile, la suite esegue anche `node --check` su `app/static/app.js` e verifica che la factory Alpine `app()` si inizializzi correttamente; in assenza di Node il test viene saltato.

## Licenza

Copyright (C) 2026 crazyworlds

Questo progetto è distribuito sotto **GNU Affero General Public License v3.0** (AGPL-3.0). Vedi il file [`LICENSE`](LICENSE) per il testo completo. In sintesi: puoi usare, studiare, modificare e ridistribuire il software, purché le versioni modificate restino sotto la stessa licenza e chiunque interagisca con esse tramite rete possa ottenerne il sorgente.

Dipendenze e asset di terze parti (Alpine.js, Tailwind CSS) sono distribuiti con licenza MIT; i rispettivi avvisi di copyright restano validi.
