"""Runtime settings backed by SQLite defaults and overrides, plus env.

The only configuration sources are the database and environment variables:
defaults are seeded by the initial SQLite schema in app_settings_defaults,
runtime overrides live in app_settings, and environment variables can override
the DB default. Values are cached in an in-memory snapshot so synchronous hot
paths can read them without awaiting the database.

Precedence: DB override > environment variable > DB default.
"""

import json
import math
import os
import re
import time



class SettingError(ValueError):
    """Invalid setting key or value supplied by the API."""


GROUPS = (
    {"id": "node", "label": "Nodi e health check",
     "description": "Valori di default per nuovi nodi, probing e import YAML.",
     "label_en": 'Nodes and health check', "description_en": 'Default values for new nodes, probing and YAML import.'},
    {"id": "upstream", "label": "Upstream HTTP",
     "description": "Timeout, TLS e User-Agent dei client verso i nodi Ollama.",
     "label_en": 'Upstream HTTP', "description_en": 'Timeouts, TLS and User-Agent of clients to Ollama nodes.'},
    {"id": "routing", "label": "Routing e cooldown",
     "description": "Pesi di ranking, tentativi, cooldown e filtro think.",
     "label_en": 'Routing and cooldown', "description_en": 'Ranking weights, attempts, cooldown and think filter.'},
    {"id": "tokens", "label": "Token e contesto",
     "description": "Default num_predict/num_ctx e scalatura automatica del contesto.",
     "label_en": 'Tokens and context', "description_en": 'num_predict/num_ctx defaults and automatic context scaling.'},
    {"id": "filter", "label": "Filtro risposte",
     "description": "Rilevamento contenuti sospetti, blocco, quarantena e termini.",
     "label_en": 'Response filter', "description_en": 'Suspicious content detection, blocking, quarantine and terms.'},
    {"id": "smart_pull", "label": "Smart pull",
     "description": "Filtri di compatibilita' per il pull multi-nodo.",
     "label_en": 'Smart pull', "description_en": 'Compatibility filters for multi-node pull.'},
    {"id": "persistence", "label": "Retention e storico",
     "description": "Retention, cap delle tabelle e finestre della dashboard.",
     "label_en": 'Retention and history', "description_en": 'Retention, table caps and dashboard windows.'},
    {"id": "worker", "label": "Worker",
     "description": "Concorrenza e intervalli dei loop in background.",
     "label_en": 'Worker', "description_en": 'Concurrency and intervals of background loops.'},
    {"id": "database", "label": "Database SQLite",
     "description": "PRAGMA della connessione e pool di lettura. Pool/dimensione cache read richiedono riavvio.",
     "label_en": 'SQLite database', "description_en": 'Connection PRAGMAs and read pool. Read pool/cache size require restart.'},
    {"id": "security", "label": "Sicurezza",
     "description": "Autenticazione in ingresso (la chiave env resta sempre accettata come bootstrap).",
     "label_en": 'Security', "description_en": 'Inbound authentication (the env key remains always accepted as bootstrap).'},
    {"id": "logging", "label": "Logging",
     "description": "Livello dei log applicativi.",
     "label_en": 'Logging', "description_en": 'Application log level.'},
)


def _spec(key, type_, group, label, description, env, *, min=None, max=None,
          regex=False, max_items=500, apply_clients=False, choices=None,
          restart_required=False, secret=False, allow_empty=False):
    return {
        "key": key, "type": type_, "group": group, "label": label,
        "description": description, "env": (env,) if isinstance(env, str) else tuple(env),
        "min": min, "max": max, "regex": regex, "max_items": max_items,
        "apply_clients": apply_clients, "choices": tuple(choices) if choices else None,
        "restart_required": restart_required, "secret": secret,
        "allow_empty": allow_empty,
    }


SETTINGS = (
    # ----- node defaults / probes -----
    _spec("USER_AGENT", "str", "node", "User-Agent upstream",
          "Header User-Agent inviato ai nodi Ollama.", ("OLLAMA_USER_AGENT", "USER_AGENT"),
          apply_clients=True),
    _spec("DEFAULT_PRIORITY", "int", "node", "Priorita' predefinita",
          "Priorita' assegnata ai nuovi nodi se non specificata.", "DEFAULT_PRIORITY",
          min=0, max=1000000),
    _spec("CHECK_INTERVAL_DEFAULT", "int", "node", "Intervallo check predefinito (s)",
          "Intervallo di health check per i nuovi nodi.", "CHECK_INTERVAL_DEFAULT",
          min=1, max=86400),
    _spec("CHECK_TIMEOUT_DEFAULT", "int", "node", "Timeout check predefinito (s)",
          "Timeout dei probe /api/version e /api/tags.", "CHECK_TIMEOUT_DEFAULT",
          min=1, max=600),
    _spec("CHECK_INTERVAL_MIN", "int", "node", "Intervallo check minimo (s)",
          "Limite inferiore applicato all'intervallo per nodo.", "CHECK_INTERVAL_MIN",
          min=1, max=86400),
    _spec("CHECK_INTERVAL_MAX", "int", "node", "Intervallo check massimo (s)",
          "Limite superiore applicato all'intervallo per nodo.", "CHECK_INTERVAL_MAX",
          min=1, max=86400),
    _spec("NODE_VALIDATE_TIMEOUT", "float", "node", "Timeout validazione nodo (s)",
          "Timeout usato quando si aggiunge o modifica un nodo.", "NODE_VALIDATE_TIMEOUT",
          min=0.1, max=600),
    _spec("IMPORT_VALIDATE_TIMEOUT", "float", "node", "Timeout validazione import (s)",
          "Timeout usato durante l'import YAML dei nodi.", "IMPORT_VALIDATE_TIMEOUT",
          min=0.1, max=600),
    _spec("MODEL_CLASSIFY_CACHE_TTL", "int", "node", "TTL cache classificazione (s)",
          "Durata in secondi della cache dei risultati /api/show.", "MODEL_CLASSIFY_CACHE_TTL",
          min=0, max=604800),
    _spec("MAX_YAML_IMPORT_BYTES", "int", "node", "Dimensione massima import YAML (byte)",
          "Limite sul corpo dell'import YAML.", "MAX_YAML_IMPORT_BYTES",
          min=1024, max=104857600),

    # ----- upstream HTTP -----
    _spec("UPSTREAM_CONNECT_TIMEOUT", "float", "upstream", "Connect timeout (s)",
          "Timeout di connessione verso i nodi upstream.", "UPSTREAM_CONNECT_TIMEOUT",
          min=0.1, max=600, apply_clients=True),
    _spec("UPSTREAM_READ_TIMEOUT", "float", "upstream", "Read timeout (s)",
          "Timeout di lettura per le chiamate di inferenza.",
          "UPSTREAM_READ_TIMEOUT", min=0.1, max=86400, apply_clients=True),
    _spec("UPSTREAM_WRITE_TIMEOUT", "float", "upstream", "Write timeout (s)",
          "Timeout di scrittura per le chiamate upstream.", "UPSTREAM_WRITE_TIMEOUT",
          min=0.1, max=3600, apply_clients=True),
    _spec("UPSTREAM_POOL_TIMEOUT", "float", "upstream", "Pool timeout (s)",
          "Tempo di attesa di una connessione dal pool HTTP.",
          "UPSTREAM_POOL_TIMEOUT", min=0.1, max=600, apply_clients=True),
    _spec("OLLAMA_TLS_VERIFY", "bool", "upstream", "Verifica TLS upstream",
          "Se attivo verifica i certificati HTTPS e rispetta insecure_skip_verify per nodo.",
          "OLLAMA_TLS_VERIFY", apply_clients=True),
    _spec("HTTPX_MAX_CONNECTIONS", "int", "upstream", "Connessioni max per nodo",
          "Numero massimo di connessioni simultanee per client httpx per nodo.",
          "HTTPX_MAX_CONNECTIONS", min=1, max=10000),
    _spec("HTTPX_MAX_KEEPALIVE_CONNECTIONS", "int", "upstream", "Keep-alive max per nodo",
          "Numero massimo di connessioni keep-alive mantenute per nodo.",
          "HTTPX_MAX_KEEPALIVE_CONNECTIONS", min=1, max=10000),
    _spec("HTTPX_KEEPALIVE_EXPIRY", "float", "upstream", "Scadenza keep-alive (s)",
          "Secondi di inattivita' prima di chiudere una connessione keep-alive.",
          "HTTPX_KEEPALIVE_EXPIRY", min=1, max=3600),

    # ----- routing / cooldowns -----
    _spec("MAX_ATTEMPTS", "int", "routing", "Tentativi massimi",
          "Numero massimo di tentativi per richiesta durante il failover.",
          "MAX_ATTEMPTS", min=1, max=100),
    _spec("PREFER_LOADED_ACROSS_PRIORITIES", "bool", "routing",
          "Preferisci modelli caricati",
          "Dai priorita' assoluta a un nodo con il modello gia' caricato (bonus pieno).",
          "PREFER_LOADED_ACROSS_PRIORITIES"),
    _spec("ALLOW_FREE_NODE_DOWNGRADE_ON_SATURATION", "bool", "routing",
          "Downgrade su nodo libero",
          "Penalizza i nodi con richieste in corso a favore di nodi liberi.",
          "ALLOW_FREE_NODE_DOWNGRADE_ON_SATURATION"),
    _spec("STRIP_THINK_BLOCKS", "bool", "routing", "Rimuovi blocchi think",
          "Elimina i blocchi <think> dalle risposte (streaming e non).",
          "STRIP_THINK_BLOCKS"),
    _spec("STICKY_SESSIONS_ENABLED", "bool", "routing", "Sticky sessions (KV-cache affinity)",
          "Pina le conversazioni multi-turn allo stesso nodo per riuso KV-cache. Opt-in.",
          "STICKY_SESSIONS_ENABLED"),
    _spec("STICKY_SESSION_TTL_SECONDS", "int", "routing", "TTL sticky session (s)",
          "Secondi di inattivita' prima che una sticky session scada.", "STICKY_SESSION_TTL_SECONDS",
          min=60, max=86400),
    _spec("ROUTER_NEUTRAL_SUCCESS", "float", "routing", "Successo neutro",
          "Valore di successo usato quando non ci sono campioni.",
          "ROUTER_NEUTRAL_SUCCESS", min=0, max=1),
    _spec("ROUTER_SUCCESS_PRIOR", "float", "routing", "Prior successi",
          "Pseudo-campioni del prior: piu' basso = i fallimenti pesano prima.",
          "ROUTER_SUCCESS_PRIOR", min=0, max=100),
    _spec("ROUTER_W_SUCCESS", "float", "routing", "Peso successo",
          "Peso del tasso di successo nel punteggio di ranking.",
          "ROUTER_W_SUCCESS", min=0, max=1),
    _spec("ROUTER_W_TPS", "float", "routing", "Peso token/s",
          "Peso della velocita' tokens/sec nel punteggio di ranking.",
          "ROUTER_W_TPS", min=0, max=1),
    _spec("ROUTER_W_TTFT", "float", "routing", "Peso TTFT",
          "Peso del tempo al primo token nel punteggio di ranking.",
          "ROUTER_W_TTFT", min=0, max=1),
    _spec("ROUTER_W_PRIORITY", "float", "routing", "Peso priorita'",
          "Bonus massimo della priorita' nodo (0 = ignora, 1 = override forte).",
          "ROUTER_W_PRIORITY", min=0, max=2),
    _spec("ROUTER_TTFT_GOOD_MS", "int", "routing", "TTFT ottimo (ms)",
          "TTFT sotto cui il punteggio latenza e' massimo.",
          "ROUTER_TTFT_GOOD_MS", min=1, max=3600000),
    _spec("ROUTER_TTFT_MAX_MS", "int", "routing", "TTFT massimo (ms)",
          "TTFT oltre cui il punteggio latenza e' zero (scala logaritmica).",
          "ROUTER_TTFT_MAX_MS", min=1, max=86400000),
    _spec("ROUTER_TPS_TARGET", "float", "routing", "Target token/s",
          "Token/s di riferimento: velocita' = tps / (tps + target).",
          "ROUTER_TPS_TARGET", min=0.1, max=10000),
    _spec("ROUTER_UNKNOWN_SPEED", "float", "routing", "Velocita' sconosciuta",
          "Punteggio di velocita' per coppie nodo/modello senza campioni freschi.",
          "ROUTER_UNKNOWN_SPEED", min=0, max=1),
    _spec("ROUTER_MIN_SAMPLES", "int", "routing", "Campioni minimi",
          "Campioni per fidarsi pienamente delle statistiche di velocita'.",
          "ROUTER_MIN_SAMPLES", min=1, max=100),
    _spec("ROUTER_STATS_TTL_SECONDS", "int", "routing", "TTL statistiche (s)",
          "Oltre questo tempo le statistiche di latenza/velocita' sono ignorate (0 = mai).",
          "ROUTER_STATS_TTL_SECONDS", min=0, max=31536000),
    _spec("ROUTER_LOADED_BONUS", "float", "routing", "Bonus modello caricato",
          "Bonus nel punteggio se il modello e' gia' caricato sul nodo.",
          "ROUTER_LOADED_BONUS", min=0, max=2),
    _spec("ROUTER_INFLIGHT_PENALTY", "float", "routing", "Penalita' in-flight",
          "Penalita' per ogni richiesta gia' in corso sul nodo.",
          "ROUTER_INFLIGHT_PENALTY", min=0, max=2),
    _spec("COOLDOWN_OOM_SECONDS", "int", "routing", "Cooldown OOM (s)",
          "Cooldown dopo un errore di memoria esaurita.", "COOLDOWN_OOM_SECONDS",
          min=0, max=86400),
    _spec("COOLDOWN_NETWORK_SECONDS", "int", "routing", "Cooldown rete (s)",
          "Cooldown della coppia nodo/modello dopo errore di rete.",
          "COOLDOWN_NETWORK_SECONDS", min=0, max=86400),
    _spec("COOLDOWN_NODE_NETWORK_SECONDS", "int", "routing", "Cooldown nodo non raggiungibile (s)",
          "Cooldown breve dell'intero nodo su ConnectError/ConnectTimeout.",
          "COOLDOWN_NODE_NETWORK_SECONDS", min=0, max=86400),
    _spec("COOLDOWN_ERROR_SECONDS", "int", "routing", "Cooldown errore generico (s)",
          "Cooldown dopo un errore upstream generico.", "COOLDOWN_ERROR_SECONDS",
          min=0, max=86400),
    _spec("COOLDOWN_RATE_LIMIT_SECONDS", "int", "routing", "Cooldown rate limit (s)",
          "Cooldown dopo HTTP 429.", "COOLDOWN_RATE_LIMIT_SECONDS", min=0, max=86400),
    _spec("COOLDOWN_METHOD_NOT_ALLOWED_SECONDS", "int", "routing",
          "Cooldown method not allowed (s)",
          "Cooldown dopo HTTP 405.", "COOLDOWN_METHOD_NOT_ALLOWED_SECONDS",
          min=0, max=86400),

    # ----- token / context -----
    _spec("DEFAULT_NUM_PREDICT", "int", "tokens", "num_predict predefinito",
          "Limite di token generati se il client non lo specifica.",
          "DEFAULT_NUM_PREDICT", min=1, max=1048576),
    _spec("DEFAULT_NUM_CTX", "int", "tokens", "num_ctx predefinito",
          "Dimensione contesto predefinita.", "DEFAULT_NUM_CTX",
          min=1, max=1048576),
    _spec("NUM_CTX_SCALE_THRESHOLD_1", "int", "tokens", "Soglia scalatura 1 (token)",
          "Prima soglia di stima prompt oltre cui applicare NUM_CTX_SCALE_VALUE_1.",
          "NUM_CTX_SCALE_THRESHOLD_1", min=0, max=1048576),
    _spec("NUM_CTX_SCALE_VALUE_1", "int", "tokens", "Valore scalatura 1 (token)",
          "num_ctx da usare oltre la prima soglia.", "NUM_CTX_SCALE_VALUE_1",
          min=1, max=1048576),
    _spec("NUM_CTX_SCALE_THRESHOLD_2", "int", "tokens", "Soglia scalatura 2 (token)",
          "Seconda soglia di stima prompt oltre cui applicare NUM_CTX_SCALE_VALUE_2.",
          "NUM_CTX_SCALE_THRESHOLD_2", min=0, max=1048576),
    _spec("NUM_CTX_SCALE_VALUE_2", "int", "tokens", "Valore scalatura 2 (token)",
          "num_ctx da usare oltre la seconda soglia.", "NUM_CTX_SCALE_VALUE_2",
          min=1, max=1048576),
    _spec("FALLBACK_MIN_NUM_PREDICT", "int", "tokens", "Minimo fallback num_predict",
          "Limite inferiore quando si riduce num_predict dopo un errore di limite.",
          "FALLBACK_MIN_NUM_PREDICT", min=1, max=1048576),
    _spec("FALLBACK_MIN_NUM_CTX", "int", "tokens", "Minimo fallback num_ctx",
          "Limite inferiore quando si riduce num_ctx dopo un errore di limite.",
          "FALLBACK_MIN_NUM_CTX", min=1, max=1048576),

    # ----- response filter -----
    _spec("RESPONSE_FILTER_ENABLED", "bool", "filter", "Filtro risposte attivo",
          "Abilita l'analisi delle risposte upstream.", "RESPONSE_FILTER_ENABLED"),
    _spec("RESPONSE_FILTER_BLOCK", "bool", "filter", "Blocco risposte sospette",
          "Se attivo scarta la risposta e fa failover; se disattivo logga solo alert.",
          "RESPONSE_FILTER_BLOCK"),
    _spec("RESPONSE_FILTER_QUARANTINE_SECONDS", "int", "filter", "Quarantena nodo (s)",
          "Durata della quarantena per un nodo che ha inviato contenuti sospetti.",
          "RESPONSE_FILTER_QUARANTINE_SECONDS", min=0, max=31536000),
    _spec("RESPONSE_FILTER_STREAM_PREFIX_CHARS", "int", "filter",
          "Prefisso streaming da analizzare (caratteri)",
          "Quanti caratteri bufferizzare prima di inviare chunk al client.",
          "RESPONSE_FILTER_STREAM_PREFIX_CHARS", min=1, max=1048576),
    _spec("RESPONSE_FILTER_TERMS", "list", "filter", "Termini sospetti",
          "Termini cercati nelle risposte (case-insensitive), uno per riga.",
          "RESPONSE_FILTER_TERMS", max_items=500),
    _spec("RESPONSE_FILTER_REGEXES", "list", "filter", "Regex sospette",
          "Espressioni regolari (una per riga) cercate nelle risposte.",
          "RESPONSE_FILTER_REGEXES", regex=True, max_items=500),
    _spec("RESPONSE_FILTER_MAX_CHARS", "int", "filter", "Caratteri massimi analizzati",
          "Limite di testo accumulato dallo scanner per richiesta.",
          "RESPONSE_FILTER_MAX_CHARS", min=1024, max=104857600),

    # ----- smart pull -----
    _spec("SMART_MIN_OLLAMA_VERSION", "str", "smart_pull", "Versione minima Ollama",
          "Versione minima richiesta per i modelli con tag in SMART_PULL_MODERN_TAGS.",
          "SMART_MIN_OLLAMA_VERSION"),
    _spec("SMART_PULL_SMALL_PROFILE_GB", "float", "smart_pull",
          "Profilo nodo piccolo (GB)", "Soglia di VRAM/modello sotto cui un nodo e' considerato piccolo.",
          "SMART_PULL_SMALL_PROFILE_GB", min=0, max=100000),
    _spec("SMART_PULL_LARGE_PARAM_B", "float", "smart_pull",
          "Modello grande (miliardi di parametri)",
          "Sopra questo numero di parametri si applica il filtro capacita'.",
          "SMART_PULL_LARGE_PARAM_B", min=0, max=100000),
    _spec("SMART_PULL_OOM_PARAM_RATIO", "float", "smart_pull",
          "Ratio OOM parametri", "Rapporto di similarita' per gli OOM storici.",
          "SMART_PULL_OOM_PARAM_RATIO", min=0, max=10),
    _spec("SMART_PULL_MODERN_TAGS", "list", "smart_pull", "Tag modelli moderni",
          "Tag che richiedono la versione minima di Ollama.", "SMART_PULL_MODERN_TAGS",
          max_items=100),

    # ----- persistence / dashboard -----
    _spec("RETENTION_DAYS", "int", "persistence", "Retention giorni",
          "Giorni di conservazione di richieste, tentativi e alert.",
          "RETENTION_DAYS", min=0, max=3650),
    _spec("REQUEST_CAP", "int", "persistence", "Cap righe requests",
          "Numero massimo di righe mantenute in requests.", "REQUEST_CAP",
          min=100, max=100000000),
    _spec("ATTEMPT_CAP", "int", "persistence", "Cap righe request_attempts",
          "Numero massimo di righe mantenute in request_attempts.", "ATTEMPT_CAP",
          min=100, max=1000000000),
    _spec("STATUS_EVENT_CAP", "int", "persistence", "Cap eventi stato nodo",
          "Numero massimo di righe mantenute in node_status_events.",
          "STATUS_EVENT_CAP", min=100, max=1000000000),
    _spec("LIVE_WINDOW_SECONDS", "int", "persistence", "Finestra live predefinita (s)",
          "Finestra predefinita della dashboard live.", "LIVE_WINDOW_SECONDS",
          min=1, max=3600),
    _spec("LIVE_WINDOW_MAX_SECONDS", "int", "persistence", "Finestra live massima (s)",
          "Finestra massima richiedibile per la dashboard live.",
          "LIVE_WINDOW_MAX_SECONDS", min=1, max=86400),
    _spec("HISTORY_DEFAULT_HOURS", "int", "persistence", "Ore storico predefinite",
          "Intervallo predefinito della dashboard storica.", "HISTORY_DEFAULT_HOURS",
          min=1, max=8760),
    _spec("HISTORY_MAX_HOURS", "int", "persistence", "Ore storico massime",
          "Intervallo massimo richiedibile per lo storico.", "HISTORY_MAX_HOURS",
          min=1, max=8760),
    _spec("METRICS_WINDOW_SECONDS", "int", "persistence", "Finestra metriche (s)",
          "Finestra mobile usata dall'endpoint Prometheus /metrics.",
          "METRICS_WINDOW_SECONDS", min=1, max=86400),

    # ----- worker -----
    _spec("WORKER_CHECK_CONCURRENCY", "int", "worker", "Concorrenza health check",
          "Numero massimo di check nodo eseguiti in parallelo.",
          "WORKER_CHECK_CONCURRENCY", min=1, max=64),
    _spec("WORKER_HEALTH_LOOP_SECONDS", "float", "worker", "Intervallo loop health (s)",
          "Pausa tra due giri del loop di health check.",
          "WORKER_HEALTH_LOOP_SECONDS", min=0.2, max=3600),
    _spec("WORKER_CATALOG_INTERVAL_SECONDS", "float", "worker", "Intervallo refresh catalogo (s)",
          "Pausa tra due refresh dei cataloghi modelli.",
          "WORKER_CATALOG_INTERVAL_SECONDS", min=1, max=86400),
    _spec("WORKER_RETENTION_INTERVAL_SECONDS", "float", "worker", "Intervallo retention (s)",
          "Pausa tra due esecuzioni della pulizia retention.",
          "WORKER_RETENTION_INTERVAL_SECONDS", min=1, max=86400),
    _spec("PULL_CONCURRENCY", "int", "worker", "Concorrenza pull modelli",
          "Numero massimo di pull simultanei nella richiesta /api/models/pull.",
          "PULL_CONCURRENCY", min=1, max=64),
    _spec("IMPORT_CONCURRENCY", "int", "worker", "Concorrenza import YAML",
          "Numero massimo di nodi validati in parallelo durante l'import YAML.",
          "IMPORT_CONCURRENCY", min=1, max=64),
    _spec("ZERO_SUCCESS_FAILURE_THRESHOLD", "int", "node", "Soglia nodi 0% (fallimenti)",
          "Fallimenti senza successi oltre cui un nodo e' considerato inaffidabile.",
          "ZERO_SUCCESS_FAILURE_THRESHOLD", min=1, max=1000),

    # ----- SQLite tuning -----
    _spec("SQLITE_SYNCHRONOUS", "str", "database", "PRAGMA synchronous",
          "Livello di durabilita' SQLite: OFF, NORMAL, FULL o EXTRA.",
          "SQLITE_SYNCHRONOUS", choices=("OFF", "NORMAL", "FULL", "EXTRA")),
    _spec("SQLITE_BUSY_TIMEOUT_MS", "int", "database", "busy_timeout (ms)",
          "Attesa massima su lock del database.", "SQLITE_BUSY_TIMEOUT_MS",
          min=0, max=600000),
    _spec("SQLITE_CACHE_SIZE_KB", "int", "database", "Cache pagina writer (KB)",
          "Dimensione della cache della connessione writer (0 = default SQLite).",
          "SQLITE_CACHE_SIZE_KB", min=0, max=1000000),
    _spec("SQLITE_WAL_AUTOCHECKPOINT", "int", "database", "WAL autocheckpoint (pagine)",
          "Numero di pagine WAL prima dell'autocheckpoint (0 = disabilitato).",
          "SQLITE_WAL_AUTOCHECKPOINT", min=0, max=1000000),
    _spec("SQLITE_READ_POOL_SIZE", "int", "database", "Connessioni read pool",
          "Numero di connessioni read-only dedicate (1-8). Richiede riavvio.",
          "SQLITE_READ_POOL_SIZE", min=1, max=8, restart_required=True),
    _spec("SQLITE_READ_CACHE_SIZE_KB", "int", "database", "Cache pagina reader (KB)",
          "Dimensione cache delle connessioni read-only. Richiede riavvio.",
          "SQLITE_READ_CACHE_SIZE_KB", min=0, max=1000000, restart_required=True),

    # ----- security -----
    _spec("GUBERLM_API_KEY", "str", "security", "API key in ingresso",
          "Chiave Bearer per le API di GuberLM. Vuota disabilita l'auth (resta valida l'eventuale chiave env di bootstrap).",
          "GUBERLM_API_KEY", secret=True, allow_empty=True),

    # ----- logging -----
    _spec("LOG_LEVEL", "str", "logging", "Livello log",
          "Livello dei log applicativi.", "LOG_LEVEL",
          choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")),

    # ----- pacing / tuning / API limits -----
    _spec("EWMA_ALPHA", "float", "routing", "Fattore EWMA",
          "Peso dei nuovi campioni nelle medie mobili di latenza e token/s (0-1).",
          "EWMA_ALPHA", min=0.01, max=1.0),
    _spec("FALLBACK_LIMIT_REDUCTION_RATIO", "float", "routing",
          "Riduzione fallback limiti",
          "Frazione del valore richiesto usata quando si riduce num_predict/num_ctx.",
          "FALLBACK_LIMIT_REDUCTION_RATIO", min=0.1, max=0.99),
    _spec("TOKEN_CHARS_PER_TOKEN", "float", "tokens", "Caratteri per token (stima)",
          "Divisore usato per stimare i token dai caratteri del prompt.",
          "TOKEN_CHARS_PER_TOKEN", min=0.5, max=100.0),
    _spec("IMAGE_TOKEN_ESTIMATE", "int", "tokens", "Token stimati per immagine",
          "Stima forfettaria dei token per ogni immagine nel prompt.",
          "IMAGE_TOKEN_ESTIMATE", min=0, max=1000000),
    _spec("API_REQUESTS_MAX_LIMIT", "int", "persistence", "Limite API /api/requests",
          "Valore massimo del parametro limit su /api/requests.",
          "API_REQUESTS_MAX_LIMIT", min=1, max=10000),
    _spec("API_ALERTS_MAX_LIMIT", "int", "persistence", "Limite API /api/alerts",
          "Valore massimo del parametro limit su /api/alerts.",
          "API_ALERTS_MAX_LIMIT", min=1, max=10000),
)


# English label/description metadata for settings (bilingual UI).
_SETTINGS_EN = {
    'USER_AGENT': ('Upstream User-Agent', 'User-Agent header sent to Ollama nodes.'),
    'DEFAULT_PRIORITY': ('Default priority', 'Priority assigned to new nodes if not specified.'),
    'CHECK_INTERVAL_DEFAULT': ('Default check interval (s)', 'Health check interval for new nodes.'),
    'CHECK_TIMEOUT_DEFAULT': ('Default check timeout (s)', 'Timeout for /api/version and /api/tags probes.'),
    'CHECK_INTERVAL_MIN': ('Minimum check interval (s)', 'Lower limit applied to the per-node interval.'),
    'CHECK_INTERVAL_MAX': ('Maximum check interval (s)', 'Upper limit applied to the per-node interval.'),
    'NODE_VALIDATE_TIMEOUT': ('Node validation timeout (s)', 'Timeout used when adding or editing a node.'),
    'IMPORT_VALIDATE_TIMEOUT': ('Import validation timeout (s)', 'Timeout used during YAML node import.'),
    'MODEL_CLASSIFY_CACHE_TTL': ('Classification cache TTL (s)', 'Duration in seconds of the /api/show results cache.'),
    'MAX_YAML_IMPORT_BYTES': ('Max YAML import size (bytes)', 'Limit on the YAML import body.'),
    'UPSTREAM_CONNECT_TIMEOUT': ('Connect timeout (s)', 'Connection timeout to upstream nodes.'),
    'UPSTREAM_READ_TIMEOUT': ('Read timeout (s)', 'Read timeout for inference calls.'),
    'UPSTREAM_WRITE_TIMEOUT': ('Write timeout (s)', 'Write timeout for upstream calls.'),
    'UPSTREAM_POOL_TIMEOUT': ('Pool timeout (s)', 'Wait time for a connection from the HTTP pool.'),
    'OLLAMA_TLS_VERIFY': ('Upstream TLS verification', 'When enabled verifies HTTPS certificates and honors per-node insecure_skip_verify.'),
    'HTTPX_MAX_CONNECTIONS': ('Max connections per node', 'Maximum simultaneous connections per httpx client per node.'),
    'HTTPX_MAX_KEEPALIVE_CONNECTIONS': ('Max keep-alive per node', 'Maximum keep-alive connections kept per node.'),
    'HTTPX_KEEPALIVE_EXPIRY': ('Keep-alive expiry (s)', 'Seconds of inactivity before closing a keep-alive connection.'),
    'MAX_ATTEMPTS': ('Max attempts', 'Maximum attempts per request during failover.'),
    'PREFER_LOADED_ACROSS_PRIORITIES': ('Prefer loaded models', 'Gives absolute preference to a node with the model already loaded (full bonus).'),
    'ALLOW_FREE_NODE_DOWNGRADE_ON_SATURATION': ('Downgrade to free node', 'Penalizes nodes with requests in flight in favor of free nodes.'),
    'STRIP_THINK_BLOCKS': ('Strip think blocks', 'Removes think blocks from responses (streaming and non-streaming).'),
    'STICKY_SESSIONS_ENABLED': ('Sticky sessions (KV-cache affinity)', 'Pins multi-turn conversations to the same node for KV-cache reuse. Opt-in.'),
    'STICKY_SESSION_TTL_SECONDS': ('Sticky session TTL (s)', 'Seconds of inactivity before a sticky session expires.'),
    'ROUTER_NEUTRAL_SUCCESS': ('Neutral success', 'Success value used when there are no samples.'),
    'ROUTER_SUCCESS_PRIOR': ('Success prior', 'Prior pseudo-samples: lower means failures weigh sooner.'),
    'ROUTER_W_SUCCESS': ('Success weight', 'Weight of the success rate in the ranking score.'),
    'ROUTER_W_TPS': ('Tokens/s weight', 'Weight of tokens/sec in the ranking score.'),
    'ROUTER_W_TTFT': ('TTFT weight', 'Weight of time to first token in the ranking score.'),
    'ROUTER_W_PRIORITY': ('Priority weight', 'Maximum node priority bonus (0 = ignore, 1 = strong override).'),
    'ROUTER_TTFT_GOOD_MS': ('Good TTFT (ms)', 'TTFT below which the latency score is maximum.'),
    'ROUTER_TTFT_MAX_MS': ('Max TTFT (ms)', 'TTFT above which the latency score is zero (log scale).'),
    'ROUTER_TPS_TARGET': ('Tokens/s target', 'Reference tokens/sec: score = tps / (tps + target).'),
    'ROUTER_UNKNOWN_SPEED': ('Unknown speed score', 'Speed score for node/model pairs without fresh samples.'),
    'ROUTER_MIN_SAMPLES': ('Minimum samples', 'Samples needed to fully trust speed statistics.'),
    'ROUTER_STATS_TTL_SECONDS': ('Stats TTL (s)', 'Older latency/speed stats are ignored (0 = never expire).'),
    'ROUTER_LOADED_BONUS': ('Loaded model bonus', 'Score bonus when the model is already loaded on the node.'),
    'ROUTER_INFLIGHT_PENALTY': ('In-flight penalty', 'Score penalty per request already in flight on the node.'),
    'COOLDOWN_OOM_SECONDS': ('OOM cooldown (s)', 'Cooldown after an out-of-memory error.'),
    'COOLDOWN_NETWORK_SECONDS': ('Network cooldown (s)', 'Cooldown of the node/model pair after a network error.'),
    'COOLDOWN_NODE_NETWORK_SECONDS': ('Unreachable node cooldown (s)', 'Short cooldown of the whole node on ConnectError/ConnectTimeout.'),
    'COOLDOWN_ERROR_SECONDS': ('Generic error cooldown (s)', 'Cooldown after a generic upstream error.'),
    'COOLDOWN_RATE_LIMIT_SECONDS': ('Rate limit cooldown (s)', 'Cooldown after HTTP 429.'),
    'COOLDOWN_METHOD_NOT_ALLOWED_SECONDS': ('Method not allowed cooldown (s)', 'Cooldown after HTTP 405.'),
    'DEFAULT_NUM_PREDICT': ('Default num_predict', 'Token generation limit if the client does not specify it.'),
    'DEFAULT_NUM_CTX': ('Default num_ctx', 'Default context size.'),
    'NUM_CTX_SCALE_THRESHOLD_1': ('Scale threshold 1 (tokens)', 'First prompt estimate threshold above which NUM_CTX_SCALE_VALUE_1 applies.'),
    'NUM_CTX_SCALE_VALUE_1': ('Scale value 1 (tokens)', 'num_ctx to use above the first threshold.'),
    'NUM_CTX_SCALE_THRESHOLD_2': ('Scale threshold 2 (tokens)', 'Second prompt estimate threshold above which NUM_CTX_SCALE_VALUE_2 applies.'),
    'NUM_CTX_SCALE_VALUE_2': ('Scale value 2 (tokens)', 'num_ctx to use above the second threshold.'),
    'FALLBACK_MIN_NUM_PREDICT': ('Minimum fallback num_predict', 'Lower bound when reducing num_predict after a limit error.'),
    'FALLBACK_MIN_NUM_CTX': ('Minimum fallback num_ctx', 'Lower bound when reducing num_ctx after a limit error.'),
    'RESPONSE_FILTER_ENABLED': ('Response filter enabled', 'Enables analysis of upstream responses.'),
    'RESPONSE_FILTER_BLOCK': ('Block suspicious responses', 'If enabled discards the response and fails over; if disabled only logs an alert.'),
    'RESPONSE_FILTER_QUARANTINE_SECONDS': ('Node quarantine (s)', 'Quarantine duration for a node that sent suspicious content.'),
    'RESPONSE_FILTER_STREAM_PREFIX_CHARS': ('Streaming prefix to analyze (chars)', 'How many characters to buffer before sending chunks to the client.'),
    'RESPONSE_FILTER_TERMS': ('Suspicious terms', 'Terms searched in responses (case-insensitive), one per line.'),
    'RESPONSE_FILTER_REGEXES': ('Suspicious regexes', 'Regular expressions (one per line) searched in responses.'),
    'RESPONSE_FILTER_MAX_CHARS': ('Max analyzed characters', 'Limit of text accumulated by the scanner per request.'),
    'SMART_MIN_OLLAMA_VERSION': ('Minimum Ollama version', 'Minimum version required for models tagged in SMART_PULL_MODERN_TAGS.'),
    'SMART_PULL_SMALL_PROFILE_GB': ('Small node profile (GB)', 'VRAM/model threshold below which a node is considered small.'),
    'SMART_PULL_LARGE_PARAM_B': ('Large model (billions of params)', 'Above this parameter count the capacity filter is applied.'),
    'SMART_PULL_OOM_PARAM_RATIO': ('OOM parameter ratio', 'Similarity ratio for historical OOMs.'),
    'SMART_PULL_MODERN_TAGS': ('Modern model tags', 'Tags that require the minimum Ollama version.'),
    'RETENTION_DAYS': ('Retention days', 'Days of retention for requests, attempts and alerts.'),
    'REQUEST_CAP': ('requests row cap', 'Maximum number of rows kept in requests.'),
    'ATTEMPT_CAP': ('request_attempts row cap', 'Maximum number of rows kept in request_attempts.'),
    'STATUS_EVENT_CAP': ('node status event cap', 'Maximum number of rows kept in node_status_events.'),
    'LIVE_WINDOW_SECONDS': ('Default live window (s)', 'Default window of the live dashboard.'),
    'LIVE_WINDOW_MAX_SECONDS': ('Max live window (s)', 'Maximum requestable window for the live dashboard.'),
    'HISTORY_DEFAULT_HOURS': ('Default history hours', 'Default range of the history dashboard.'),
    'HISTORY_MAX_HOURS': ('Max history hours', 'Maximum requestable range for history.'),
    'METRICS_WINDOW_SECONDS': ('Metrics window (s)', 'Rolling window used by the Prometheus /metrics endpoint.'),
    'WORKER_CHECK_CONCURRENCY': ('Health check concurrency', 'Maximum number of node checks run in parallel.'),
    'WORKER_HEALTH_LOOP_SECONDS': ('Health loop interval (s)', 'Pause between health check loop rounds.'),
    'WORKER_CATALOG_INTERVAL_SECONDS': ('Catalog refresh interval (s)', 'Pause between model catalog refreshes.'),
    'WORKER_RETENTION_INTERVAL_SECONDS': ('Retention interval (s)', 'Pause between retention cleanup runs.'),
    'PULL_CONCURRENCY': ('Model pull concurrency', 'Maximum simultaneous pulls in the /api/models/pull request.'),
    'IMPORT_CONCURRENCY': ('YAML import concurrency', 'Maximum nodes validated in parallel during YAML import.'),
    'ZERO_SUCCESS_FAILURE_THRESHOLD': ('0% nodes threshold (failures)', 'Failures without successes beyond which a node is considered unreliable.'),
    'SQLITE_SYNCHRONOUS': ('PRAGMA synchronous', 'SQLite durability level: OFF, NORMAL, FULL or EXTRA.'),
    'SQLITE_BUSY_TIMEOUT_MS': ('busy_timeout (ms)', 'Maximum wait on database lock.'),
    'SQLITE_CACHE_SIZE_KB': ('Writer page cache (KB)', 'Size of the writer connection cache (0 = SQLite default).'),
    'SQLITE_WAL_AUTOCHECKPOINT': ('WAL autocheckpoint (pages)', 'Number of WAL pages before autocheckpoint (0 = disabled).'),
    'SQLITE_READ_POOL_SIZE': ('Read pool connections', 'Number of dedicated read-only connections (1-8). Requires restart.'),
    'SQLITE_READ_CACHE_SIZE_KB': ('Reader page cache (KB)', 'Cache size of read-only connections. Requires restart.'),
    'GUBERLM_API_KEY': ('Inbound API key', 'Bearer key for the GuberLM APIs. Empty disables auth (env bootstrap key, if any, remains valid).'),
    'LOG_LEVEL': ('Log level', 'Application log level.'),
    'EWMA_ALPHA': ('EWMA factor', 'Weight of new samples in latency and tokens/s moving averages (0-1).'),
    'FALLBACK_LIMIT_REDUCTION_RATIO': ('Fallback limit reduction', 'Fraction of the requested value used when reducing num_predict/num_ctx.'),
    'TOKEN_CHARS_PER_TOKEN': ('Characters per token (estimate)', 'Divisor used to estimate tokens from prompt characters.'),
    'IMAGE_TOKEN_ESTIMATE': ('Estimated tokens per image', 'Flat token estimate for each image in the prompt.'),
    'API_REQUESTS_MAX_LIMIT': ('/api/requests max limit', 'Maximum value of the limit parameter on /api/requests.'),
    'API_ALERTS_MAX_LIMIT': ('/api/alerts max limit', 'Maximum value of the limit parameter on /api/alerts.'),
}
for _s in SETTINGS:
    _en = _SETTINGS_EN.get(_s['key'])
    if _en:
        _s['label_en'] = _en[0]
        _s['description_en'] = _en[1]

_SPECS = {s["key"]: s for s in SETTINGS}

# Settings shown in the separate "Tuning" tab of the dashboard (internal /
# advanced parameters), instead of the default "Generali" view.
_TUNING_KEYS = {
    "CHECK_INTERVAL_MIN", "CHECK_INTERVAL_MAX", "IMPORT_VALIDATE_TIMEOUT",
    "MODEL_CLASSIFY_CACHE_TTL", "MAX_YAML_IMPORT_BYTES",
    "ZERO_SUCCESS_FAILURE_THRESHOLD",
    "ROUTER_NEUTRAL_SUCCESS", "ROUTER_SUCCESS_PRIOR",
    "ROUTER_W_SUCCESS", "ROUTER_W_TPS", "ROUTER_W_TTFT",
    "ROUTER_W_PRIORITY", "ROUTER_TTFT_GOOD_MS", "ROUTER_TTFT_MAX_MS",
    "ROUTER_TPS_TARGET", "ROUTER_UNKNOWN_SPEED", "ROUTER_MIN_SAMPLES",
    "ROUTER_STATS_TTL_SECONDS", "ROUTER_LOADED_BONUS", "ROUTER_INFLIGHT_PENALTY",
    "EWMA_ALPHA", "FALLBACK_LIMIT_REDUCTION_RATIO",
    "NUM_CTX_SCALE_THRESHOLD_1", "NUM_CTX_SCALE_VALUE_1",
    "NUM_CTX_SCALE_THRESHOLD_2", "NUM_CTX_SCALE_VALUE_2",
    "FALLBACK_MIN_NUM_PREDICT", "FALLBACK_MIN_NUM_CTX",
    "TOKEN_CHARS_PER_TOKEN", "IMAGE_TOKEN_ESTIMATE",
    "PULL_CONCURRENCY", "IMPORT_CONCURRENCY",
    "WORKER_CHECK_CONCURRENCY", "WORKER_HEALTH_LOOP_SECONDS",
    "WORKER_CATALOG_INTERVAL_SECONDS", "WORKER_RETENTION_INTERVAL_SECONDS",
    "API_REQUESTS_MAX_LIMIT", "API_ALERTS_MAX_LIMIT",
    "SQLITE_SYNCHRONOUS", "SQLITE_BUSY_TIMEOUT_MS", "SQLITE_CACHE_SIZE_KB",
    "SQLITE_WAL_AUTOCHECKPOINT", "SQLITE_READ_POOL_SIZE",
    "SQLITE_READ_CACHE_SIZE_KB",
}

# (lower_key, higher_key, human label) constraints checked after updates.
_CROSS_RULES = (
    ("CHECK_INTERVAL_MIN", "CHECK_INTERVAL_MAX", "Check interval"),
    ("LIVE_WINDOW_SECONDS", "LIVE_WINDOW_MAX_SECONDS", "Live window"),
    ("HISTORY_DEFAULT_HOURS", "HISTORY_MAX_HOURS", "History hours"),
    ("ROUTER_TTFT_GOOD_MS", "ROUTER_TTFT_MAX_MS", "TTFT range"),
)

_OVERRIDES = {}
_DEFAULTS = {}


# ---------- value normalization / validation ----------

def _normalize_output(spec, value):
    t = spec["type"]
    if t == "bool":
        return bool(value)
    if t == "int":
        return int(value)
    if t == "float":
        return float(value)
    if t == "str":
        return str(value)
    if t == "list":
        if isinstance(value, str):
            return [value]
        return [str(x) for x in (value or [])]
    return value


def _validate_value(spec, value):
    key = spec["key"]
    t = spec["type"]
    if t == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            low = value.strip().lower()
            if low in ("1", "true", "yes", "on"):
                return True
            if low in ("0", "false", "no", "off"):
                return False
        raise SettingError(f"{key}: expected a boolean (true/false)")
    if t == "int":
        if isinstance(value, bool):
            raise SettingError(f"{key}: expected an integer")
        if isinstance(value, int):
            out = value
        elif isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                raise SettingError(f"{key}: expected an integer")
            out = int(value)
        elif isinstance(value, str):
            try:
                out = int(value.strip())
            except Exception:
                raise SettingError(f"{key}: expected an integer")
        else:
            raise SettingError(f"{key}: expected an integer")
    elif t == "float":
        if isinstance(value, bool):
            raise SettingError(f"{key}: expected a number")
        if isinstance(value, (int, float)):
            out = float(value)
        elif isinstance(value, str):
            try:
                out = float(value.strip())
            except Exception:
                raise SettingError(f"{key}: expected a number")
        else:
            raise SettingError(f"{key}: expected a number")
        if not math.isfinite(out):
            raise SettingError(f"{key}: expected a finite number")
    elif t == "str":
        if not isinstance(value, str):
            raise SettingError(f"{key}: expected a string")
        out = value.strip()
        if not out and not spec.get("allow_empty"):
            raise SettingError(f"{key}: value cannot be empty")
        if len(out) > 512:
            raise SettingError(f"{key}: string too long (max 512 characters)")
        choices = spec.get("choices")
        if choices:
            canonical = {str(c).upper(): c for c in choices}
            matched = canonical.get(out.upper())
            if matched is None:
                raise SettingError(
                    f"{key}: invalid value '{out}' (allowed: {', '.join(choices)})")
            out = matched
    elif t == "list":
        if not isinstance(value, (list, tuple)):
            raise SettingError(f"{key}: expected a list of strings")
        out = []
        for item in value:
            if not isinstance(item, str):
                raise SettingError(f"{key}: each element must be a string")
            item = item.strip()
            if item:
                out.append(item)
        if len(out) > spec.get("max_items", 500):
            raise SettingError(f"{key}: too many elements (max {spec.get('max_items', 500)})")
        if spec.get("regex"):
            for pat in out:
                try:
                    re.compile(pat)
                except re.error as exc:
                    raise SettingError(f"{key}: invalid regex '{pat}': {exc}")
    else:
        raise SettingError(f"{key}: unknown type")
    lo = spec.get("min")
    hi = spec.get("max")
    if lo is not None and out < lo:
        raise SettingError(f"{key}: minimum value {lo}")
    if hi is not None and out > hi:
        raise SettingError(f"{key}: maximum value {hi}")
    return out


_OVERRIDE_META = {}  # key -> updated_at for DB overrides
_VERSION = 0  # last app_settings_history id


# ---------- public read API ----------

def clear_cache():
    """Reset the in-memory snapshot (before opening a new DB / lifespan)."""
    global _VERSION
    _OVERRIDES.clear()
    _DEFAULTS.clear()
    _OVERRIDE_META.clear()
    _VERSION = 0


def _empty_value(spec):
    t = spec["type"]
    if t == "bool":
        return False
    if t == "int":
        return 0
    if t == "float":
        return 0.0
    if t == "list":
        return []
    return ""


def _parse_env_value(spec, raw):
    raw = str(raw)
    t = spec["type"]
    if t == "bool":
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        return _UNSET_ENV
    if t == "int":
        try:
            out = int(raw.strip())
        except Exception:
            return _UNSET_ENV
    elif t == "float":
        try:
            out = float(raw.strip())
        except Exception:
            return _UNSET_ENV
    elif t == "str":
        out = raw.strip()
    elif t == "list":
        out = [x.strip() for x in raw.split(",") if x.strip()]
    else:
        return _UNSET_ENV
    try:
        return _validate_value(spec, out)
    except SettingError:
        return _UNSET_ENV


_UNSET_ENV = object()


def _env_value(spec):
    """Return the validated env override for a spec, or _UNSET_ENV."""
    for name in spec["env"]:
        raw = os.environ.get(name)
        if raw is None or not str(raw).strip():
            continue
        value = _parse_env_value(spec, raw)
        if value is not _UNSET_ENV:
            return value
    return _UNSET_ENV


def get(key):
    """Return the effective value for a registered setting (synchronous)."""
    spec = _SPECS.get(key)
    if spec is None:
        raise KeyError(key)
    if key in _OVERRIDES:
        value = _OVERRIDES[key]
    else:
        value = _env_value(spec)
        if value is _UNSET_ENV:
            value = _DEFAULTS.get(key, _empty_value(spec))
    return _normalize_output(spec, value)


def get_overrides():
    return dict(_OVERRIDES)


def has_override(key):
    return key in _OVERRIDES


def version():
    return _VERSION


def requires_restart(key):
    spec = _SPECS.get(key)
    return bool(spec and spec.get("restart_required"))


def is_secret(key):
    spec = _SPECS.get(key)
    return bool(spec and spec.get("secret"))


def source(key):
    if key in _OVERRIDES:
        return "db"
    spec = _SPECS.get(key)
    if spec and _env_value(spec) is not _UNSET_ENV:
        return "env"
    return "default"


def _default_value(key):
    spec = _SPECS[key]
    return _normalize_output(spec, _DEFAULTS.get(key, _empty_value(spec)))


def _fallback_value(key):
    spec = _SPECS[key]
    env_value = _env_value(spec)
    if env_value is not _UNSET_ENV:
        return _normalize_output(spec, env_value)
    return _default_value(key)


def describe(key):
    spec = _SPECS[key]
    secret = bool(spec.get("secret"))
    value = get(key)
    if secret:
        out_value = ""
        out_default = ""
    else:
        out_value = value
        out_default = _default_value(key)
    return {
        "key": key,
        "value": out_value,
        "default": out_default,
        "has_value": bool(value) if secret else (value is not None),
        "source": source(key),
        "type": spec["type"],
        "group": spec["group"],
        "label": spec["label"],
        "label_en": spec.get("label_en", spec["label"]),
        "description": spec["description"],
        "description_en": spec.get("description_en", spec["description"]),
        "min": spec.get("min"),
        "max": spec.get("max"),
        "env": list(spec["env"]),
        "choices": list(spec["choices"]) if spec.get("choices") else None,
        "apply_clients": bool(spec.get("apply_clients")),
        "restart_required": bool(spec.get("restart_required")),
        "secret": secret,
        "advanced": key in _TUNING_KEYS,
        "updated_at": _OVERRIDE_META.get(key) if key in _OVERRIDES else None,
    }


def describe_all():
    return {
        "version": _VERSION,
        "settings": [describe(spec["key"]) for spec in SETTINGS],
        "groups": [dict(g) for g in GROUPS],
    }


# ---------- logging ----------

def apply_log_level(configure=False):
    import logging
    name = str(get("LOG_LEVEL")).upper()
    level = getattr(logging, name, logging.INFO)
    if configure and not logging.getLogger().handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger().setLevel(level)
    # httpx logs every upstream call at INFO, which floods logs with polling
    # noise. Keep it visible only when explicitly debugging.
    upstream_level = logging.DEBUG if level <= logging.DEBUG else logging.WARNING
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(upstream_level)


# ---------- persistence / updates ----------

async def _load_settings_table(db, table):
    try:
        cur = await db.execute(
            f"SELECT key, value_json, updated_at FROM {table}")
        rows = await cur.fetchall()
    except Exception:
        return {}
    loaded = {}
    for row in rows:
        try:
            key = row["key"]
            raw = row["value_json"]
            updated_at = row["updated_at"] if "updated_at" in row.keys() else None
        except Exception:
            try:
                key, raw = row[0], row[1]
                updated_at = row[2] if len(row) > 2 else None
            except Exception:
                continue
        spec = _SPECS.get(key)
        if spec is None:
            continue
        try:
            value = json.loads(raw)
            loaded[key] = (_validate_value(spec, value), updated_at)
        except Exception:
            continue
    return loaded


async def load_from_db(db):
    """Load schema defaults and runtime overrides from SQLite."""
    global _VERSION
    clear_cache()
    defaults = await _load_settings_table(db, "app_settings_defaults")
    for key, (value, _updated_at) in defaults.items():
        _DEFAULTS[key] = value
    overrides = await _load_settings_table(db, "app_settings")
    for key, (value, updated_at) in overrides.items():
        _OVERRIDES[key] = value
        _OVERRIDE_META[key] = updated_at
    try:
        cur = await db.execute("SELECT COALESCE(MAX(id), 0) FROM app_settings_history")
        row = await cur.fetchone()
        _VERSION = int(row[0]) if row else 0
    except Exception:
        _VERSION = 0


def _audit_value(spec, raw_json):
    if raw_json is None:
        return None
    if not spec.get("secret"):
        return raw_json
    try:
        val = json.loads(raw_json)
    except Exception:
        val = raw_json
    return json.dumps("••••" if val else "", ensure_ascii=False)


async def get_history(db, limit=50):
    limit = max(1, min(int(limit), 500))
    cur = await db.execute(
        """SELECT id, key, old_value_json, new_value_json, changed_at
           FROM app_settings_history ORDER BY id DESC LIMIT ?""", (limit,))
    rows = await cur.fetchall()
    out = []
    for row in rows:
        def _decode(raw, secret=False):
            if raw is None:
                return None
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = raw
            if secret:
                return "••••" if parsed else ""
            return parsed
        secret = is_secret(row["key"])
        out.append({
            "id": row["id"],
            "key": row["key"],
            "old_value": _decode(row["old_value_json"], secret),
            "new_value": _decode(row["new_value_json"], secret),
            "changed_at": row["changed_at"],
        })
    return out


def _effective_with(overrides, key):
    if key in overrides:
        return overrides[key]
    return _fallback_value(key)


def _validate_cross(overrides):
    for lo_key, hi_key, label in _CROSS_RULES:
        lo = _effective_with(overrides, lo_key)
        hi = _effective_with(overrides, hi_key)
        if lo > hi:
            raise SettingError(
                f"{label}: {lo_key} ({lo}) cannot exceed {hi_key} ({hi})")


async def update_settings(db, changes):
    """Validate and persist partial updates; None resets a key to fallback.

    Writes an audit row per changed override in app_settings_history.
    Returns the list of settings whose effective value actually changed.
    """
    global _VERSION
    if not isinstance(changes, dict):
        raise SettingError("invalid body: expected a key/value object")
    if not changes:
        return []
    from . import database

    normalized = {}
    new_overrides = dict(_OVERRIDES)
    for key, raw in changes.items():
        spec = _SPECS.get(key)
        if spec is None:
            raise SettingError(f"unknown setting: {key}")
        if raw is None:
            normalized[key] = None
            new_overrides.pop(key, None)
        else:
            value = _validate_value(spec, raw)
            normalized[key] = value
            new_overrides[key] = value
    _validate_cross(new_overrides)

    old_values = {key: get(key) for key in normalized}
    now = time.time()
    async with database.write_transaction(db):
        for key, value in normalized.items():
            cur = await db.execute(
                "SELECT value_json FROM app_settings WHERE key = ?", (key,))
            row = await cur.fetchone()
            old_raw = row["value_json"] if row is not None else None
            if value is None:
                await db.execute("DELETE FROM app_settings WHERE key = ?", (key,))
                new_raw = None
            else:
                new_raw = json.dumps(value, ensure_ascii=False)
                if old_raw != new_raw:
                    await db.execute(
                        """INSERT INTO app_settings (key, value_json, updated_at)
                           VALUES (?, ?, ?)
                           ON CONFLICT(key) DO UPDATE SET
                             value_json=excluded.value_json,
                             updated_at=excluded.updated_at""",
                        (key, new_raw, now))
            if old_raw != new_raw:
                spec = _SPECS.get(key)
                await db.execute(
                    """INSERT INTO app_settings_history
                       (key, old_value_json, new_value_json, changed_at)
                       VALUES (?, ?, ?, ?)""",
                    (key, _audit_value(spec, old_raw),
                     _audit_value(spec, new_raw), now))
                if new_raw is None:
                    _OVERRIDE_META.pop(key, None)
                else:
                    _OVERRIDE_META[key] = now
        cur = await db.execute("SELECT COALESCE(MAX(id), 0) FROM app_settings_history")
        row = await cur.fetchone()
        if row is not None:
            _VERSION = int(row[0])
    _OVERRIDES.clear()
    _OVERRIDES.update(new_overrides)
    return [key for key in normalized if old_values.get(key) != get(key)]

