"""Prometheus / OpenMetrics text exposition endpoint (/metrics).

Metrics are gathered from the in-memory cluster state (nodes, router stats,
in-flight requests, cooldowns, quarantines) plus read-only rolling-window
aggregates and the persisted alert count from the SQLite read pool. No schema
changes or writes are performed.
"""

import math
import time

from fastapi import APIRouter, Request
from fastapi.responses import Response

from .. import database, deps, settings

router = APIRouter()

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
OPENMETRICS_CONTENT_TYPE = "application/openmetrics-text; version=1.0.0; charset=utf-8"


class _Family:
    __slots__ = ("name", "type", "help", "samples")

    def __init__(self, name, type_, help_):
        self.name = name
        self.type = type_
        self.help = help_
        self.samples = []

    def add(self, labels, value):
        if value is None:
            return
        self.samples.append((labels or {}, value))


def _family(families, name, type_, help_):
    fam = _Family(name, type_, help_)
    families.append(fam)
    return fam


def _escape_label(value):
    return (str(value).replace("\\", "\\\\")
            .replace("\n", "\\n").replace('"', '\\"'))


def _escape_help(text):
    return str(text).replace("\\", "\\\\").replace("\n", "\\n")


def _format_labels(labels):
    if not labels:
        return ""
    parts = []
    for key in sorted(labels):
        value = labels[key]
        if value is None:
            continue
        parts.append(f'{key}="{_escape_label(value)}"')
    return "{" + ",".join(parts) + "}"


def _format_value(value):
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "+Inf" if number > 0 else "-Inf"
    if number.is_integer() and abs(number) < 1e15:
        return f"{number:.1f}"
    return repr(number)


def _render(families, openmetrics=False):
    lines = []
    for fam in families:
        if fam.type == "counter" and openmetrics and fam.name.endswith("_total"):
            family_name = fam.name[:-6]
            sample_name = fam.name
        else:
            family_name = fam.name
            sample_name = fam.name
        type_line = f"# TYPE {family_name} {fam.type}"
        help_line = f"# HELP {family_name} {_escape_help(fam.help)}"
        if openmetrics:
            lines.extend((type_line, help_line))
        else:
            lines.extend((help_line, type_line))
        for labels, value in fam.samples:
            rendered = _format_value(value)
            if rendered is None:
                continue
            lines.append(f"{sample_name}{_format_labels(labels)} {rendered}")
    if openmetrics:
        lines.append("# EOF")
    return "\n".join(lines) + "\n"


def _usage_stats(raw):
    raw = raw or {}
    total = int(raw.get("requests") or 0)
    ok = int(raw.get("ok") or 0)
    errors = int(raw.get("fail") or 0)
    gen_tokens = int(raw.get("gen_tokens") or 0)
    gen_ms = float(raw.get("gen_ms") or 0)
    tps = None
    if gen_ms > 0 and gen_tokens > 0:
        tps = gen_tokens / (gen_ms / 1000.0)
    avg_latency = raw.get("avg_latency_ms")
    avg_ttft = raw.get("avg_ttft_ms")
    return {
        "requests": total,
        "ok": ok,
        "errors": errors,
        "success_rate": (ok / total) if total else None,
        "failovers": int(raw.get("failovers") or 0),
        "latency_ms_avg": (float(avg_latency) if avg_latency is not None else None),
        "ttft_ms_avg": (float(avg_ttft) if avg_ttft is not None else None),
        "tokens_per_sec": tps,
    }


def _round_or_none(value, digits=3):
    if value is None:
        return None
    return round(float(value), digits)


async def collect_metrics(app, now=None):
    now = time.time() if now is None else float(now)
    state = app.state
    nodes = list(deps.nodes(app))
    node_names = {n["id"]: n.get("name") or str(n["id"]) for n in nodes}
    node_ids = set(node_names)
    router_state = getattr(state, "router", None)
    catalog = getattr(state, "catalog", None) or {}
    ps = getattr(state, "ps", None) or {}
    active_requests = getattr(router_state, "active_requests", None) or {}
    in_flight_map = getattr(router_state, "in_flight", None) or {}

    online = sum(1 for n in nodes if n.get("online"))
    enabled = sum(1 for n in nodes if int(n.get("enabled", 1)))
    total_in_flight = sum(int(v or 0) for v in in_flight_map.values())
    in_flight = max(total_in_flight, len(active_requests))

    quarantines = {}
    for n in nodes:
        nid = n["id"]
        until = None
        if router_state is not None:
            try:
                until = router_state.node_quarantined_until(nid)
            except Exception:
                until = None
        remaining = max(0.0, float(until) - now) if until else 0.0
        quarantines[nid] = (bool(until), remaining)

    node_cooldowns = {}
    for nid, until in dict(getattr(router_state, "node_cooldowns", None) or {}).items():
        if until and float(until) > now:
            try:
                node_cooldowns[int(nid)] = float(until) - now
            except (TypeError, ValueError):
                continue

    pair_cooldowns = {}
    for key, until in dict(getattr(router_state, "cooldowns", None) or {}).items():
        if not until or float(until) <= now:
            continue
        try:
            nid = int(key[0])
            model = str(key[1])
        except (TypeError, ValueError, IndexError):
            continue
        if nid in node_ids:
            pair_cooldowns[(nid, model)] = float(until) - now

    loaded_by_node = {}
    vram_by_node = {}
    unique_loaded = set()
    total_loaded = 0
    total_vram = 0
    catalog_count = 0
    for n in nodes:
        nid = n["id"]
        loaded = list(ps.get(nid) or [])
        loaded_by_node[nid] = loaded
        unique_loaded.update(loaded)
        total_loaded += len(loaded)
        models = list(catalog.get(nid) or [])
        catalog_count += len(models)
        names = set(loaded)
        vram = sum(int(m.get("size") or 0) for m in models
                   if m.get("name") in names)
        vram_by_node[nid] = vram
        total_vram += vram

    window_s = max(1, int(settings.get("METRICS_WINDOW_SECONDS")))
    since = now - window_s
    usage_summary = {}
    usage_by_node = {}
    alerts_total = 0
    alerts_window = 0
    try:
        db = deps.read_db(app)
        usage_summary = await database.get_usage_summary(db, since)
        usage_by_node = {
            row.get("node_id"): row
            for row in await database.get_usage_by_node(db, since)
        }
        alerts_total = await database.count_response_alerts(db, 0.0)
        alerts_window = await database.count_response_alerts(db, since)
    except Exception:
        pass
    usage = _usage_stats(usage_summary)

    stats = dict(getattr(router_state, "stats", None) or {})
    node_successes = {nid: 0 for nid in node_ids}
    node_errors_total = {nid: 0 for nid in node_ids}
    model_rows = []
    for key, st in stats.items():
        try:
            nid = int(key[0])
            model = str(key[1])
        except (TypeError, ValueError, IndexError):
            continue
        if nid not in node_ids:
            continue
        st = st or {}
        successes = int(st.get("successes") or 0)
        failures = int(st.get("failures") or 0)
        node_successes[nid] += successes
        node_errors_total[nid] += failures
        model_rows.append((nid, model, st, successes, failures))
    model_rows.sort(key=lambda row: (row[0], row[1]))

    families = []

    _family(families, "ollabrain_up", "gauge",
            "1 if the metrics endpoint is reachable.").add(None, 1)
    _family(families, "ollabrain_nodes_total", "gauge",
            "Number of configured Ollama nodes.").add(None, len(nodes))
    _family(families, "ollabrain_nodes_enabled", "gauge",
            "Number of enabled Ollama nodes.").add(None, enabled)
    _family(families, "ollabrain_nodes_online", "gauge",
            "Number of nodes currently online.").add(None, online)
    _family(families, "ollabrain_nodes_offline", "gauge",
            "Number of nodes currently offline.").add(None, len(nodes) - online)
    _family(families, "ollabrain_nodes_quarantined", "gauge",
            "Number of nodes currently quarantined by the response filter.").add(
                None, sum(1 for q in quarantines.values() if q[0]))
    _family(families, "ollabrain_in_flight", "gauge",
            "Requests currently in flight across the cluster.").add(None, in_flight)
    _family(families, "ollabrain_requests_window", "gauge",
            f"Requests completed in the last {window_s} seconds.").add(
                None, usage["requests"])
    _family(families, "ollabrain_requests_errors_window", "gauge",
            f"Failed requests in the last {window_s} seconds.").add(
                None, usage["errors"])
    _family(families, "ollabrain_requests_success_rate_window", "gauge",
            f"Successful request ratio in the last {window_s} seconds.").add(
                None, _round_or_none(usage["success_rate"], 4))
    _family(families, "ollabrain_requests_failovers_window", "gauge",
            f"Requests requiring failover in the last {window_s} seconds.").add(
                None, usage["failovers"])
    _family(families, "ollabrain_request_latency_ms_avg", "gauge",
            f"Average request latency in milliseconds over the last {window_s} seconds.").add(
                None, _round_or_none(usage["latency_ms_avg"], 1))
    _family(families, "ollabrain_request_ttft_ms_avg", "gauge",
            f"Average time to first token in milliseconds over the last {window_s} seconds.").add(
                None, _round_or_none(usage["ttft_ms_avg"], 1))
    _family(families, "ollabrain_tokens_per_sec", "gauge",
            f"Average generated tokens per second over the last {window_s} seconds.").add(
                None, _round_or_none(usage["tokens_per_sec"], 2))
    _family(families, "ollabrain_alerts_total", "gauge",
            "Response-filter alerts persisted in the database (subject to retention).").add(
                None, int(alerts_total))
    _family(families, "ollabrain_alerts_window", "gauge",
            f"Response-filter alerts recorded in the last {window_s} seconds.").add(
                None, int(alerts_window))
    _family(families, "ollabrain_catalog_models", "gauge",
            "Total model entries across node catalogs.").add(None, catalog_count)
    _family(families, "ollabrain_loaded_models", "gauge",
            "Unique models loaded in VRAM across nodes.").add(None, len(unique_loaded))
    _family(families, "ollabrain_loaded_instances", "gauge",
            "Total loaded model instances across nodes.").add(None, total_loaded)
    _family(families, "ollabrain_loaded_vram_bytes", "gauge",
            "Total VRAM bytes of loaded models across nodes.").add(None, total_vram)

    node_info = _family(families, "ollabrain_node_info", "gauge",
                        "Node metadata; value is always 1.")
    node_online = _family(families, "ollabrain_node_online", "gauge",
                          "1 if the node is online, 0 otherwise.")
    node_enabled = _family(families, "ollabrain_node_enabled", "gauge",
                           "1 if the node is enabled, 0 otherwise.")
    node_in_flight = _family(families, "ollabrain_node_in_flight", "gauge",
                             "In-flight upstream requests on the node.")
    node_latency = _family(families, "ollabrain_node_latency_ms", "gauge",
                           "Last node health-check latency in milliseconds.")
    node_last_check = _family(families, "ollabrain_node_last_check_timestamp_seconds",
                              "gauge", "Unix timestamp of the last node health check.")
    node_quarantined = _family(families, "ollabrain_node_quarantined", "gauge",
                               "1 if the node is quarantined, 0 otherwise.")
    node_q_remaining = _family(
        families, "ollabrain_node_quarantine_remaining_seconds", "gauge",
        "Seconds remaining in the node quarantine (0 if not quarantined).")
    node_cd_remaining = _family(
        families, "ollabrain_node_cooldown_seconds", "gauge",
        "Seconds remaining in the node-level network cooldown (0 if none).")
    node_cd_models = _family(
        families, "ollabrain_node_cooldown_models", "gauge",
        "Active per-model cooldowns on the node.")
    node_models_total = _family(families, "ollabrain_node_models_total", "gauge",
                                "Models known in the node catalog.")
    node_models_loaded = _family(families, "ollabrain_node_models_loaded", "gauge",
                                 "Models currently loaded in VRAM on the node.")
    node_vram = _family(families, "ollabrain_node_vram_loaded_bytes", "gauge",
                        "VRAM bytes of loaded models on the node.")
    node_requests = _family(families, "ollabrain_node_requests_window", "gauge",
                            f"Requests handled by the node in the last {window_s} seconds.")
    node_errors = _family(families, "ollabrain_node_errors_window", "gauge",
                          f"Failed requests on the node in the last {window_s} seconds.")
    node_failovers = _family(families, "ollabrain_node_failovers_window", "gauge",
                             f"Failovers on the node in the last {window_s} seconds.")
    node_latency_avg = _family(
        families, "ollabrain_node_latency_ms_avg", "gauge",
        f"Average request latency in milliseconds on the node over the last {window_s} seconds.")
    node_ttft_avg = _family(
        families, "ollabrain_node_ttft_ms_avg", "gauge",
        f"Average time to first token in milliseconds on the node over the last {window_s} seconds.")
    node_tps = _family(
        families, "ollabrain_node_tokens_per_sec", "gauge",
        f"Average generated tokens per second on the node over the last {window_s} seconds.")
    node_successes_total = _family(
        families, "ollabrain_node_successes_total", "counter",
        "Total successful upstream attempts for the node.")
    node_errors_total_fam = _family(
        families, "ollabrain_node_errors_total", "counter",
        "Total failed upstream attempts for the node.")

    model_successes = _family(
        families, "ollabrain_node_model_successes_total", "counter",
        "Total successful upstream attempts for the node and model.")
    model_errors = _family(
        families, "ollabrain_node_model_errors_total", "counter",
        "Total failed upstream attempts for the node and model.")
    model_ttft = _family(
        families, "ollabrain_node_model_ttft_ms", "gauge",
        "EWMA time to first token in milliseconds for the node and model.")
    model_tps = _family(
        families, "ollabrain_node_model_tokens_per_sec", "gauge",
        "EWMA generation speed in tokens per second for the node and model.")
    model_cooldown = _family(
        families, "ollabrain_node_model_cooldown_seconds", "gauge",
        "Seconds remaining in the node/model cooldown (0 if none).")

    cd_model_counts = {}
    for (nid, _model) in pair_cooldowns:
        cd_model_counts[nid] = cd_model_counts.get(nid, 0) + 1

    ordered_nodes = sorted(nodes, key=lambda n: (int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
                                                 n.get("name") or "", n["id"]))
    for n in ordered_nodes:
        nid = n["id"]
        labels = {"node_id": nid, "node_name": node_names[nid]}
        info_labels = dict(labels)
        info_labels.update({
            "url": n.get("url") or "",
            "priority": int(n.get("priority", settings.get("DEFAULT_PRIORITY"))),
            "enabled": 1 if int(n.get("enabled", 1)) else 0,
        })
        node_info.add(info_labels, 1)
        node_online.add(labels, 1 if n.get("online") else 0)
        node_enabled.add(labels, 1 if int(n.get("enabled", 1)) else 0)
        node_in_flight.add(labels, int(in_flight_map.get(nid, 0) or 0))
        latency_ms = n.get("latency_ms")
        if latency_ms is not None:
            node_latency.add(labels, float(latency_ms))
        last_check = n.get("last_check")
        if last_check:
            node_last_check.add(labels, float(last_check))
        is_quarantined, q_remaining = quarantines.get(nid, (False, 0.0))
        node_quarantined.add(labels, 1 if is_quarantined else 0)
        node_q_remaining.add(labels, round(q_remaining, 3))
        node_cd_remaining.add(labels, round(node_cooldowns.get(nid, 0.0), 3))
        node_cd_models.add(labels, cd_model_counts.get(nid, 0))
        node_models_total.add(labels, len(catalog.get(nid) or []))
        node_models_loaded.add(labels, len(loaded_by_node.get(nid) or []))
        node_vram.add(labels, int(vram_by_node.get(nid, 0)))
        nu = _usage_stats(usage_by_node.get(nid))
        node_requests.add(labels, nu["requests"])
        node_errors.add(labels, nu["errors"])
        node_failovers.add(labels, nu["failovers"])
        node_latency_avg.add(labels, _round_or_none(nu["latency_ms_avg"], 1))
        node_ttft_avg.add(labels, _round_or_none(nu["ttft_ms_avg"], 1))
        node_tps.add(labels, _round_or_none(nu["tokens_per_sec"], 2))
        node_successes_total.add(labels, node_successes.get(nid, 0))
        node_errors_total_fam.add(labels, node_errors_total.get(nid, 0))

    for nid, model, st, successes, failures in model_rows:
        labels = {
            "node_id": nid,
            "node_name": node_names[nid],
            "model": model,
        }
        model_successes.add(labels, successes)
        model_errors.add(labels, failures)
        ttft = st.get("ttft")
        if ttft is not None:
            model_ttft.add(labels, float(ttft))
        tps = st.get("tps")
        if tps is not None:
            model_tps.add(labels, float(tps))

    cooldown_pairs = set(pair_cooldowns)
    cooldown_pairs.update((nid, model) for nid, model, _st, _s, _f in model_rows)
    for nid, model in sorted(cooldown_pairs):
        labels = {"node_id": nid, "node_name": node_names[nid], "model": model}
        remaining = pair_cooldowns.get((nid, model), 0.0)
        model_cooldown.add(labels, round(remaining, 3))

    return families


@router.get("/metrics")
async def metrics(request: Request):
    """Prometheus text 0.0.4 / OpenMetrics 1.0 exposition of cluster state."""
    accept = (request.headers.get("accept") or "").lower()
    openmetrics = "application/openmetrics-text" in accept
    try:
        families = await collect_metrics(request.app)
    except Exception:
        families = []
        _family(families, "ollabrain_up", "gauge",
                "1 if the metrics endpoint is reachable.").add(None, 0)
    payload = _render(families, openmetrics=openmetrics)
    content_type = (OPENMETRICS_CONTENT_TYPE if openmetrics
                    else PROMETHEUS_CONTENT_TYPE)
    return Response(content=payload, media_type=content_type)
